"""Check both agreement response formats against the actual returned PDF."""

from base64 import b64decode
from contextlib import contextmanager
from hashlib import sha256
import json

import pymupdf as pdf


def agreement_coordinates(response):
    """Decode the shared signing header and check the JSON body agrees with it."""
    (header,) = response.headers.get_list("x-signature-coordinates-base64")
    areas = json.loads(b64decode(header, validate=True).decode("utf-8"))
    if response.request.url.path == "/generate-pdf-base64":
        assert response.json()["coordinates"] == areas
    return areas


@contextmanager
def open_agreement(response):
    """Read the response as a downstream eSign client using bottom-left PDF points."""
    assert response.status_code == 200, response.text[:200]
    if response.request.url.path == "/generate-pdf":
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-disposition"].startswith('attachment; filename="')
        data = response.content
    else:
        assert response.request.url.path == "/generate-pdf-base64"
        assert response.headers["content-type"] == "application/json"
        assert "content-disposition" not in response.headers
        body = response.json()
        assert set(body) == {"base64Data", "coordinates"}
        data = b64decode(body["base64Data"], validate=True)
    assert data.startswith(b"%PDF-")
    assert sha256(data).hexdigest() == response.headers["x-pdf-sha256"]
    with pdf.open(stream=data, filetype="pdf") as doc:
        coordinates = agreement_coordinates(response)
        assert isinstance(coordinates, list) and len(coordinates) == 2
        assert [area["pageNumber"] for area in coordinates] == [
            page.number + 1 for page in doc if page.search_for("Authorised Signatory/ies")
        ]
        for area in coordinates:
            assert set(area) == {"pageNumber", "lly", "llx", "urx", "ury"}
            assert all(type(n) is int for n in area.values())
            page = doc[area["pageNumber"] - 1]
            height = page.rect.height
            box = pdf.Rect(area["llx"], height - area["ury"], area["urx"], height - area["lly"])
            assert box.width > 180 and box.height > 70 and page.rect.contains(box)
            (caption,) = page.search_for("Authorised Signatory/ies")
            assert box.x0 < caption.x0 < caption.x1 < box.x1
            assert 5 < caption.y0 - box.y1 < 8
            assert any(
                box.x0 < h.x0 < h.x1 < box.x1 and 5 < box.y0 - h.y1 < 8
                for h in page.search_for("For Tata Capital Limited")
            )
            assert page.get_textbox(box).strip() == ""
            pixels = page.get_pixmap(clip=box)
            assert min(pixels.samples) == 255
        yield doc
