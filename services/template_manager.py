"""Validate packaged templates and mappings once per worker at startup."""

from services.kfs_consent import add_consent_captions
from services.charge_layout import center_table_text
from services.timing import phase
from copy import deepcopy
from hashlib import sha256
import json
from services.resource_monitor import receipt, stamp
import math
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import get_args

import pymupdf as fitz

from core.tw_paths import APPLICATION_FOLDER, BASE_DIR, KFS_FOLDER, TERMS_FOLDER, TOPUP_FOLDER
from adapters.salesforce_topup import ANNEXURES, TERMS_TYPE, TOPUP_TYPE
from services.lender_signatures import lender_coordinates
from services.topup_filler import prepare_topup
from models.schemas import RegionalLanguage
from services.errors import DocumentError

CO_APPLICANT_FOLDER = (
    APPLICATION_FOLDER / "TW_Digital_Application_Form with Co-Applicant"
)
APPLICANT_FOLDER = APPLICATION_FOLDER / "TW_Digital_Application_Form with Applicant"
APP_FORM_TYPE = "TW_APPLICATION_FORM"
KFS_FORM_TYPE = "TW_KFS"
TYPES = (APP_FORM_TYPE, KFS_FORM_TYPE, *ANNEXURES)
REGIONAL_LANGUAGES = get_args(RegionalLanguage)
LANGUAGES = ("english", *REGIONAL_LANGUAGES)


def document_languages(kind):
    """Select the supported languages for the requested document family."""
    return LANGUAGES if kind == APP_FORM_TYPE else REGIONAL_LANGUAGES

COLUMNS = (
    "installment_no",
    "date",
    "outstanding_principal",
    "principal",
    "interest",
    "total",
)
FONTS = {"helv", "hebo", "cour", "tiro"}


class TemplateNotFound(DocumentError):
    pass


def require(condition, rule):
    """Raise a mapping error identifying the failed layout rule."""
    if not condition:
        raise ValueError(rule)


def number(value):
    """Require a finite numeric coordinate or dimension."""
    require(
        type(value) in (int, float) and math.isfinite(value), "Expected a finite number"
    )
    return value


def rectangle(values, bounds):
    """Validate a four-coordinate rectangle against its containing bounds."""
    require(
        isinstance(values, list) and len(values) == 4,
        "Expected four rectangle coordinates",
    )
    rect = fitz.Rect([number(v) for v in values])
    require(
        not rect.is_empty and bounds.contains(rect),
        "Rectangle must have positive area and fit inside its bounds",
    )
    return rect


def validate_mapping(mapping, document, kind, language):
    """Check field geometry and document-specific layout rules against the template."""
    require(
        kind in TYPES and language in document_languages(kind),
        "Unsupported document_type or language",
    )
    if kind in ANNEXURES:
        require(
            mapping["document_type"] == ANNEXURES[kind]
            and mapping["language"] == language
            and mapping["page_count"] == len(document)
            and "valuation_fees" in mapping["fields"]
            and len(mapping["fields"]) == (56 if kind == TERMS_TYPE else 45),
            "Annexure document or field count mismatch",
        )
        if kind == TERMS_TYPE:
            require(
                mapping["language_selector"]["source"] == "metadata.PreferredLanguage"
                and mapping["defaults"]["missing_policy"] == "preserve_template"
                and mapping["defaults"]["null_policy"] == "na",
                "Unexpected terms policies",
            )
    else:
        require(
            mapping["schema_version"] == 2
            and mapping["document_type"] == kind
            and mapping["language"] == language
            and isinstance(mapping["mapping_version"], str)
            and mapping["mapping_version"].strip(),
            "Expected schema_version 2, matching document_type and language, and a nonempty mapping_version",
        )
    fields = mapping["fields"]
    require(
        isinstance(fields, dict) and bool(fields), "fields must be a nonempty object"
    )
    required = [] if kind in ANNEXURES else mapping["required_fields"]
    require(
        isinstance(required, list) and set(required) <= fields.keys(),
        "required_fields must list configured fields",
    )
    require(
        set(required) == {k for k, v in fields.items() if v.get("required") is True},
        "required_fields must match the required flags",
    )
    for key, field in fields.items():
        try:
            spec = {**mapping.get("defaults", {}), **field}
            require(
                isinstance(key, str)
                and key.strip()
                and type(field["required"]) is bool,
                "Expected a nonempty field name and boolean required flag",
            )
            if kind in ANNEXURES:
                if kind == TERMS_TYPE and spec["type"] == "image":
                    require(
                        key in ("borrower_signature", "co_borrower_signature")
                        and spec["format"] == "image"
                        and spec["page"] == len(document),
                        "Invalid signature field",
                    )
                    spec.update(type="textbox", format="text")
                require(
                    spec["type"] == "textbox"
                    and spec["format"]
                    in (
                        "text",
                        "address",
                        "city_tick",
                        "date",
                        "timestamp",
                        "frequency",
                        "disclosure",
                        "currency",
                        "count",
                        "months",
                        "rate",
                    ),
                    "Invalid annexure field",
                )
                if spec["source"] is None:
                    spec["source"] = key
                if spec["format"] == "city_tick":
                    require(
                        set(spec["tick_centers"])
                        == {"Kochi", "Chennai", "Kolkata", "Delhi"},
                        "Expected four city options",
                    )
                    for x, y in spec["tick_centers"].values():
                        rectangle(
                            [x - 4, y - 4, x + 4, y + 4],
                            document[spec["page"] - 1].rect,
                        )
                if "label_rect" in spec:
                    require(key == "valuation_fees", "Unexpected label layout")
                    page = document[spec["page"] - 1]
                    label = rectangle(spec["label_rect"], page.rect)
                    require(
                        label.x0 < spec["rect"][0] < label.x1
                        and page.get_textbox(label).split() == " ".join(spec["label_lines"]).split(),
                        "Unexpected valuation label",
                    )
                if "placeholder_rect" in spec:
                    require(
                        (
                            key in {"webtop_no", "interest_rate", "other_penal_charges"}
                            or (
                                kind == TERMS_TYPE
                                and key
                                in {
                                    "extra_fee_serial",
                                    "originating_re",
                                    "partner_re",
                                    "blended_interest_rate",
                                }
                            )
                        )
                        and bool(spec.get("placeholder_words")),
                        "Unknown placeholder",
                    )
                    rectangle(
                        spec["placeholder_rect"],
                        fitz.Rect(spec["rect"]) + (-3, -3, 3, 3),
                    )

            require(
                isinstance(spec.get("source", key), str)
                and spec.get("source", key).strip(),
                "source must be a nonempty string",
            )
            if kind not in ANNEXURES:
                require(
                    spec.get("format", "text") in ("text", "currency"),
                    "format must be text or currency",
                )
                if spec.get("format") == "currency":
                    require(kind == KFS_FORM_TYPE, "Currency format requires KFS")
            source_key = spec.get("source", key)
            if (
                kind in (KFS_FORM_TYPE, *ANNEXURES)
                or "address" in key.lower()
                or "address" in source_key.lower()
            ):
                require(
                    spec["overflow_policy"] == "error",
                    "overflow_policy must be error for disclosures and addresses",
                )
            require(
                type(spec["page"]) is int and 1 <= spec["page"] <= len(document),
                "page must be a valid one-based page number",
            )
            page = document[spec["page"] - 1]
            require(page.rotation == 0, "Mapped pages must have zero rotation")
            size = number(spec["font_size"])
            require(
                0 < number(spec["minimum_font_size"]) <= size <= 72,
                "minimum_font_size and font_size must be positive, ordered and at most 72",
            )
            font = spec["font_name"]
            require(font in FONTS or (kind in ANNEXURES and font == "Helvetica"), "Unsupported font_name")
            require(
                spec["alignment"] in ("left", "center", "right"),
                "alignment must be left, center or right",
            )
            require(
                spec["overflow_policy"] in ("error", "skip")
                and (not field["required"] or spec["overflow_policy"] == "error"),
                "overflow_policy must be error or skip; required fields must use error",
            )
            require(
                spec["null_policy"] in ("blank", "na", "error")
                and (not field["required"] or spec["null_policy"] != "blank"),
                "null_policy must be blank, na or error; required fields cannot be blank",
            )
            if "color" in spec:
                require(
                    len(spec["color"]) == 3
                    and all(0 <= number(c) <= 1 for c in spec["color"]),
                    "color must have three RGB components between zero and one",
                )
            typ = spec["type"]
            if "control" in spec:
                require(
                    kind == APP_FORM_TYPE
                    and typ == "checkbox"
                    and spec["control"] == "radio",
                    "control must be a radio on an application checkbox",
                )
                require(
                    set(spec["options"]) == {"true", "false"},
                    "Radio options must have true and false positions",
                )
            if kind not in ANNEXURES and ("placeholder_rect" in spec or "placeholder" in spec):
                require(
                    kind == KFS_FORM_TYPE
                    and typ == "textbox"
                    and spec.get("placeholder") == "<IRR %>",
                    "placeholder must be <IRR %> in a KFS textbox",
                )
                target = rectangle(spec["placeholder_rect"], fitz.Rect(spec["rect"]))
                require(
                    any(hit == target for hit in page.search_for(spec["placeholder"])),
                    "placeholder_rect must match the printed placeholder",
                )
            if "vertical_alignment" in spec:
                require(
                    typ == "textbox" and (spec["vertical_alignment"] == "middle" or
                        (kind in ANNEXURES and spec["vertical_alignment"] == "top")),
                    "vertical_alignment must be middle on a textbox",
                )
            if typ == "textbox":
                rectangle(spec["rect"], page.rect)
            else:
                require(
                    typ in ("checkbox", "text"),
                    "type must be textbox, checkbox or text",
                )
                points = spec["options"] if typ == "checkbox" else {key: spec}
                require(bool(points), "Missing text or checkbox position")
                face = fitz.Font(font)
                for opt, pos in points.items():
                    x, y = number(pos["x"]), number(pos["y"])
                    width = (
                        face.text_length(spec.get("mark", "X"), fontsize=size)
                        if typ == "checkbox"
                        else number(spec["max_width"])
                    )
                    rectangle(
                        [
                            x,
                            y - size * face.ascender,
                            x + width,
                            y - size * face.descender,
                        ],
                        page.rect,
                    )
                    if typ == "checkbox":
                        require(
                            opt == opt.strip().lower() and opt,
                            "options must use nonempty lowercase keys",
                        )
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ValueError(f"fields.{key}: {exc}") from None
    if kind == KFS_FORM_TYPE:
        require(
            {"borrower_name", "sanctioned_loan_amount"} <= set(required),
            "required_fields must include borrower_name and sanctioned_loan_amount",
        )
        table = mapping["repayment_table"]
        require(
            type(table["source_page"]) is int
            and 1 <= table["source_page"] <= len(document),
            "repayment_table.source_page must be a valid one-based page number",
        )
        page = document[table["source_page"] - 1]
        require(
            page.rotation == 0, "repayment_table.source_page must have zero rotation"
        )
        header, body, notes, footer = [
            rectangle(table[k], page.rect)
            for k in ("header_rect", "body_rect", "notes_rect", "footer_rect")
        ]
        if "masthead_rect" in table:
            require(
                rectangle(table["masthead_rect"], page.rect).y1
                <= table["continuation_header_y"],
                "masthead_rect must end above continuation_header_y",
            )
        require(
            header.y1 <= body.y0 < body.y1 <= notes.y0 < notes.y1 <= footer.y0,
            "Repayment header, body, notes and footer must appear in order",
        )
        require(
            [c["key"] for c in table["columns"]] == list(COLUMNS),
            "repayment_table.columns must match the six schedule columns in order",
        )
        require(
            all(1.25 <= number(c.get("horizontal_padding", 3)) <= 3
                for c in table["columns"]),
            "Schedule horizontal padding must be between 1.25 and 3 points",
        )
        widths = [number(c["width"]) for c in table["columns"]]
        require(
            all(w > 6 for w in widths) and abs(sum(widths) - body.width) < 0.02,
            "Column widths must exceed six points and fill the table",
        )
        require(
            all(
                c["alignment"] in ("LEFT", "RIGHT", "CENTER") for c in table["columns"]
            ),
            "Unsupported repayment column alignment",
        )
        require(
            abs(header.x0 - body.x0) < 0.02 and abs(header.width - body.width) < 0.02,
            "Schedule header and body must align horizontally",
        )
        require(
            0 < number(table["font_size"]) <= 36,
            "Schedule font_size must be positive and at most 36",
        )
        require(
            number(table["row_height"]) >= 1.5 * table["font_size"] + 2,
            "row_height must accommodate the schedule font",
        )
        require(
            0 <= number(table["continuation_header_y"])
            and number(table["notes_gap"]) >= 0,
            "continuation_header_y and notes_gap must be nonnegative",
        )
        require(
            body.height >= table["row_height"], "body_rect must fit one schedule row"
        )
        require(
            table["continuation_header_y"]
            + header.height
            + table["row_height"]
            + table["notes_gap"]
            + notes.height
            <= footer.y0,
            "Continuation page must fit the header, a row and notes above the footer",
        )
        # Static values must survive replacement and relocation of these regions.
        for key, f in fields.items():
            spec = {**mapping.get("defaults", {}), **f}
            if spec.get("location") == "notes":
                require(
                    spec["page"] == table["source_page"] and spec["type"] == "textbox",
                    "Notes field must be a textbox on the schedule page",
                )
                rectangle(spec["rect"], notes)
                if "replace_rect" in spec:
                    rectangle(spec["replace_rect"], fitz.Rect(spec["rect"]))
                continue
            require(
                "location" not in spec and "replace_rect" not in spec,
                "Only notes fields may specify location or replace_rect",
            )
            if spec["page"] == table["source_page"]:
                # A field inside a replaced or relocated region would be lost.
                require(
                    spec["type"] == "textbox", "Schedule page fields must be textboxes"
                )
                location = fitz.Rect(spec["rect"])
                corridor = fitz.Rect(
                    min(body.x0, notes.x0), body.y0, max(body.x1, notes.x1), notes.y1
                )
                require(
                    not location.intersects(corridor)
                    and not location.intersects(header),
                    f"fields.{key}: overlaps the schedule header or notes corridor",
                )


class TemplateManager:
    def __init__(self, root=BASE_DIR):
        """Initialize resource paths, approval policy and per-variant validation caches."""
        self.root = Path(root)
        self._cache = {}
        self.expires = {}
        self.fingerprints = {}
        self.wall_now = lambda: datetime.now(UTC)
        policy = os.getenv("REQUIRE_TEMPLATE_APPROVAL", "0")
        if policy not in {"0", "1"}:
            raise ValueError("REQUIRE_TEMPLATE_APPROVAL must be 0 or 1")
        self.require_approval = policy == "1"
        self.production_lambda = False
        self.versions = {}
        self.validated_pairs = {}
        self._details = {}

    def paths(self, kind, language, applicant_only=False):
        """Resolve template, mapping and approval paths for a supported document variant."""
        if kind not in TYPES:
            raise DocumentError(
                "UNSUPPORTED_DOCUMENT_TYPE", "Unsupported document type."
            )
        if language not in document_languages(kind):
            raise DocumentError("UNSUPPORTED_LANGUAGE", "Unsupported language.")
        if kind == TERMS_TYPE:
            sub, prefix = TERMS_FOLDER, "TW_Terms_Conditions"
        elif kind == TOPUP_TYPE:
            sub, prefix = TOPUP_FOLDER, "TW_Top_Up"
        elif kind == KFS_FORM_TYPE:
            sub, prefix = KFS_FOLDER, "TW_Key_Facts_Statement"
        elif applicant_only:
            sub, prefix = APPLICANT_FOLDER, "TW_Digital_Application_Form_with_Applicant"
        else:
            sub, prefix = (
                CO_APPLICANT_FOLDER,
                "TW_Digital_Application_Form_with_Co-Applicant",
            )
        stem = f"{prefix}_{language}"
        return (
            self.root / "templates" / sub / (
                f"TW Terms and Conditions- v.08 (20260106)_{language.title()}.pdf"
                if kind == TERMS_TYPE else f"TW Top-Up Terms and Conditions- v.06 (20260106)_{language.title()}.pdf"
                if kind in ANNEXURES else f"{stem}.pdf"
            ),
            self.root / "config" / sub / f"{stem}_fields.json",
            self.root / "config" / sub / f"{stem}_approval.json",
        )

    def _inspect(self, kind, language, applicant_only=False):
        """Inspect the PDF and field map and record the variant's availability diagnostics."""
        pdf, config, approval = self.paths(kind, language, applicant_only)
        details = dict(
            templatePresent=pdf.is_file(),
            mappingPresent=config.is_file(),
            approvalPresent=approval.is_file(),
            templateReadable=None,
            mappingSchemaValid=None,
            approvalMatches=False,
        )
        self._details[kind, language, applicant_only] = details
        if not details["templatePresent"]:
            raise TemplateNotFound(
                "TEMPLATE_NOT_FOUND", f"Provide original {kind} {pdf.name}.", 404
            )
        if not details["mappingPresent"]:
            raise TemplateNotFound(
                "MAPPING_NOT_FOUND", f"Provide verified {kind} {config.name}.", 404
            )
        try:
            data = pdf.read_bytes()
            raw = config.read_bytes()
            try:
                mapping = json.loads(raw)
            except (UnicodeError, ValueError):
                raise DocumentError(
                    "MAPPING_INVALID", f"Invalid {kind} {config.name}.", 409
                ) from None
            details["templateReadable"] = False
            try:
                source = fitz.open(stream=data, filetype="pdf")
            except Exception:
                raise DocumentError(
                    "TEMPLATE_INVALID",
                    f"Provide a readable original {kind} {pdf.name}.",
                    409,
                ) from None
            with source as doc:
                if not doc.is_pdf or doc.is_repaired or doc.needs_pass or not len(doc):
                    raise DocumentError(
                        "TEMPLATE_INVALID",
                        f"Provide a readable original {kind} {pdf.name}.",
                        409,
                    )
                details["templateReadable"] = True
                details["mappingSchemaValid"] = False
                validate_mapping(mapping, doc, kind, language)
                template_digest = sha256(data).hexdigest()
                require(
                    mapping["template_sha256"] == template_digest,
                    "template_sha256 must match the packaged PDF",
                )
                if kind in ANNEXURES:
                    require(mapping["template"] == pdf.name, "Annexure template mismatch")
                    mapping["lender_coordinates"] = lender_coordinates(doc, mapping["fields"])
                    prepared = prepare_topup(doc, mapping)
                    if kind == TOPUP_TYPE:
                        data = prepared
                details["mappingSchemaValid"] = True
            if kind == KFS_FORM_TYPE and mapping.get("charge_layout"):
                data = center_table_text(data, mapping["charge_layout"])
            if kind == KFS_FORM_TYPE and (heading := mapping["repayment_table"].get("heading_layout")):
                data = center_table_text(data, [heading], bold=True)
            if kind == KFS_FORM_TYPE and "consent_rows" in mapping:
                data = add_consent_captions(
                    data, language, mapping["consent_rows"], config.parent / "fonts"
                )
            self.validated_pairs[kind, language, applicant_only] = (
                template_digest,
                sha256(raw).hexdigest(),
            )
            # Honor signed-off configurations from earlier releases when supplied.
            approval_digest = None
            if not details["approvalPresent"] and self.require_approval:
                raise ValueError("approval file required")
            if details["approvalPresent"]:
                approval_bytes = approval.read_bytes()
                approval_digest = sha256(approval_bytes).hexdigest()
                try:
                    expiry = receipt(
                        approval_bytes, template_digest, sha256(raw).hexdigest(),
                        release=self.production_lambda,
                    )
                except (ValueError, KeyError, TypeError, AttributeError):
                    raise DocumentError(
                        "MAPPING_NOT_VERIFIED",
                        f"Review {kind} {config.name} against its original.",
                        409,
                    ) from None
                details["expiresAt"] = expiry.isoformat()
                self.expires[kind, language, applicant_only] = expiry
                details["approvalMatches"] = True
            self.versions[kind, language, applicant_only] = (
                template_digest,
                sha256(raw).hexdigest(),
                approval_digest,
            )
            return data, mapping
        except DocumentError:
            raise
        except Exception as exc:
            raise DocumentError(
                "MAPPING_INVALID", f"{config.name}: {exc}", 409
            ) from None

    def _load(self, kind, language, applicant_only=False):
        """Cache the first inspection result, including failures, for this variant."""
        key = kind, language, applicant_only
        self.paths(*key)
        if key not in self._cache:
            self.fingerprints[key] = stamp(self.paths(*key))
            try:
                self._cache[key] = self._inspect(*key)
            except DocumentError as exc:
                self._details[key]["diagnostic"] = str(exc)
                self._cache[key] = ("MAPPING_NOT_VERIFIED", str(exc), 409)

    def _cached_resource(self, kind, language, applicant_only=False):
        """Return a validated resource or surface its cached error or expired approval."""
        key = kind, language, applicant_only
        value = self._cache[key]
        if len(value) == 3:
            raise DocumentError(*value)
        if key in self.expires and self.wall_now() >= self.expires[key]:
            raise DocumentError(
                "MAPPING_NOT_VERIFIED", "Template approval expired.", 409
            )
        return value

    def current(self, kind, language, single):
        """Reuse this manager only while the requested files match the cached fingerprint."""
        key = kind, language, single
        # Lambda validates a variant on first use. Keep it on this manager so
        # future requests reuse the same verified bytes and mapping.
        if key not in self.fingerprints or stamp(self.paths(*key)) == self.fingerprints[key]:
            return self
        manager = TemplateManager(self.root)
        manager.require_approval = self.require_approval
        manager.production_lambda = self.production_lambda
        manager.wall_now = self.wall_now
        return manager

    @phase("templateResolutionMs")
    def resolve(self, kind, language, applicant_only=False):
        """Return template bytes and a private copy of the mapping for one render."""
        self._load(kind, language, applicant_only)
        data, mapping = self._cached_resource(kind, language, applicant_only)
        return data, deepcopy(mapping)

    def template_path(self, kind, language):
        """Resolve the default variant before exposing its template path."""
        self.resolve(kind, language)
        return self.paths(kind, language)[0]

    def mapping(self, kind, language):
        """Return an independent copy of the default variant's field configuration."""
        return self.resolve(kind, language)[1]

    def signing_areas(self, kind, language):
        """Reuse the immutable coordinates from the exact edition used for rendering."""
        _, mapping = self._cached_resource(kind, language)
        return mapping["lender_coordinates"]

    def preload(self):
        """Inspect supported document and language combinations before reporting availability."""
        for kind in TYPES:
            for lang in document_languages(kind):
                self._load(kind, lang)
                if kind == APP_FORM_TYPE:
                    self._load(kind, lang, True)

    def available_document_types(self):
        """Load the resources and summarize availability by document type."""
        self.preload()
        return self.cached_document_types()

    def cached_document_types(self):
        """Build the document registry from cached results without preloading resources."""
        result = {}
        for kind in TYPES:
            states = {}
            resources = {}
            for lang in document_languages(kind):
                try:
                    self._cached_resource(kind, lang)
                    states[lang] = "READY"
                except DocumentError as exc:
                    states[lang] = exc.code
                resources[lang] = dict(self._details[kind, lang, False])
            langs = sorted(k for k, v in states.items() if v == "READY")
            result[kind] = dict(
                status="READY" if langs else "UNAVAILABLE",
                languages=langs,
                availability=states,
                resources=resources,
            )
        variants = {}
        for lang in LANGUAGES:
            try:
                self._cached_resource(APP_FORM_TYPE, lang, True)
                variants[lang] = "READY"
            except DocumentError as exc:
                variants[lang] = exc.code
        result[APP_FORM_TYPE]["applicantOnlyAvailability"] = variants
        result[APP_FORM_TYPE]["applicantOnlyResources"] = {
            lang: dict(self._details[APP_FORM_TYPE, lang, True]) for lang in LANGUAGES
        }
        return result

    def available_languages(self, document_type=APP_FORM_TYPE):
        """List the languages available for one document type."""
        return self.available_document_types()[document_type]["languages"]
