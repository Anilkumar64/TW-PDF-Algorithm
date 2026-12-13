"""Position the existing, shaped text of KFS charge cells in their original grid."""
from hashlib import sha256
from math import isfinite

import pymupdf as fitz

from services.errors import DocumentError
from services.pdf_validator import check_preserved


def require(condition):
    """Stop charge layout processing when a template constraint fails."""
    if not condition:
        raise DocumentError("MAPPING_INVALID", "Invalid KFS charge layout.", 409)


def center_charges(original, layout):
    """Center existing charge text while protecting content outside the mapped cells."""
    with fitz.open(stream=original, filetype="pdf") as result, fitz.open(
        stream=original, filetype="pdf"
    ) as reference:
        for plan in layout:
            page = result[plan["page"] - 1]
            streams = page.get_contents()
            require(len(streams) == 1)
            content = page.read_contents()
            require(sha256(content).hexdigest() == plan["sha256"])
            edits = []
            for scale, dx, dy, ranges in plan["lines"]:
                require(0 < scale <= 1 and all(map(isfinite, (scale, dx, dy))))
                matrix = f"q {scale:.7f} 0 0 {scale:.7f} {dx:.5f} {dy:.5f} cm\n".encode()
                for start, end in ranges:
                    require(content[start:start + 2] == b"BT" and content[end - 2:end] == b"ET")
                    edits.append((start, end, matrix))
            pieces = []
            cursor = 0
            for start, end, matrix in sorted(edits):
                require(cursor <= start < end <= len(content))
                pieces.extend((content[cursor:start], matrix, content[start:end], b"\nQ "))
                cursor = end
            pieces.append(content[cursor:])
            result.update_stream(streams[0], b"".join(pieces))
            boxes = [fitz.Rect(box) for box in plan["regions"]]
            require(all(page.rect.contains(box) and not box.is_empty for box in boxes))
            check_preserved(reference[page.number], page, boxes)
        return result.tobytes(garbage=0, deflate=True, no_new_id=True)
