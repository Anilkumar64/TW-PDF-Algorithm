"""Exercise the KFS row planner and check real PDFs at each early page boundary."""

from functools import lru_cache
import json
from math import floor
import re

import pymupdf
import pytest

from services.table_generator import plan_pagination
from services.template_manager import TemplateManager
from settings import MAX_KFS_ROWS
from test_kfs_passthrough import ROUTES, irregular, read_result
from test_service import NAMES


@lru_cache
def geometry(lang):
    path = TemplateManager().paths("TW_KFS", lang)[1]
    table = json.loads(path.read_bytes())["repayment_table"]
    head, body, notes, footer = [
        pymupdf.Rect(table[k])
        for k in ("header_rect", "body_rect", "notes_rect", "footer_rect")
    ]
    height = table["row_height"]
    start = table["continuation_header_y"] + head.height
    reserve = table["notes_gap"] + notes.height
    first = floor(body.height / height)
    first_last = min(first, floor((notes.y0 - table["notes_gap"] - body.y0) / height))
    middle = floor((footer.y0 - start) / height)
    last = floor((footer.y0 - start - reserve) / height)
    return table["source_page"] - 1, first, first_last, middle, last


def plan(lang, count):
    _, first, first_last, middle, last = geometry(lang)
    return plan_pagination(
        count,
        first_page_capacity=first,
        first_final_capacity=first_last,
        continuation_capacity=middle,
        continuation_final_capacity=last,
    )


@pytest.mark.parametrize("lang", NAMES)
@pytest.mark.parametrize("count", range(1, MAX_KFS_ROWS + 1))
def test_every_length(lang, count):
    _, first, first_last, middle, last = geometry(lang)
    pages = plan(lang, count)
    assert [i for start, end in pages for i in range(start, end)] == list(range(count))
    for i, (start, end) in enumerate(pages):
        assert 0 < end - start <= (middle if i else first)
    assert pages[-1][1] - pages[-1][0] <= (first_last if len(pages) == 1 else last)
    # A shorter layout must be unable to contain all rows and the final notes.
    if len(pages) == 2:
        assert count > first_last
    if len(pages) > 2:
        assert count > first + (len(pages) - 3) * middle + last


@pytest.mark.parametrize("lang", NAMES)
@pytest.mark.parametrize("transition", [1, 2])
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_actual_page_break(client, lang, transition, offset):
    source, first, first_last, _, last = geometry(lang)
    count = (first_last if transition == 1 else first + last) + offset
    body = irregular(lang, count)
    for index, row in enumerate(body["repaymentSchedule"]["installments"]):
        row["installmentNumber"] = f"QA{index:03d}"
    route = ROUTES[transition - 1]
    response = client.post(route, params={"language": lang}, json=body)
    with pymupdf.open(stream=read_result(response, route)) as doc:
        expected = plan(lang, count)
        assert len(expected) == transition + (offset > 0)
        assert len(doc) == source + len(expected)
        for i, (start, end) in enumerate(expected):
            words = doc[source + i].get_text("words", sort=True)
            labels = [w[4] for w in words if re.fullmatch(r"QA[0-9]{3}", w[4])]
            assert labels == [f"QA{row:03d}" for row in range(start, end)]
