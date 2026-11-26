"""
Automated tests for the pdshl terminal PDF viewer.

Uses Textual's own test harness (app.run_test() + Pilot) to simulate real
keypresses without needing an actual terminal — this is what lets these
tests run in GitHub Actions, which has no TTY at all.
"""

import sys
import os
import asyncio
import pymupdf as fitz
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from pdshl.app import PdshlApp


@pytest.fixture
def sample_pdf(tmp_path):
    """A small throwaway PDF with known, predictable content so tests can
    assert on exact pages/words without depending on any real file."""
    path = tmp_path / "sample.pdf"
    doc = fitz.open()
    words = ["apple", "banana", "cherry", "date", "elderberry"]
    for i, word in enumerate(words):
        page = doc.new_page()
        page.insert_text(
            (50, 72), f"This is page {i + 1}, the special word here is {word}."
        )
    doc.save(str(path))
    return str(path)


@pytest.fixture
def repeated_word_pdf(tmp_path):
    """A single page with one word repeated several times, for testing
    that all occurrences on a page get highlighted, not just the first."""
    path = tmp_path / "repeated.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text(
        (50, 72),
        "The cell is important. Every cell has parts. A cell theory explains cells.",
    )
    doc.save(str(path))
    return str(path)


# --- Core navigation ---


@pytest.mark.asyncio
async def test_opens_and_shows_first_page(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test():
        assert app.page_index == 0
        assert app.num_pages == 5


@pytest.mark.asyncio
async def test_j_and_k_navigate_pages(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        await pilot.press("j")
        await pilot.pause()
        assert app.page_index == 1

        await pilot.press("j")
        await pilot.pause()
        assert app.page_index == 2

        await pilot.press("k")
        await pilot.pause()
        assert app.page_index == 1


@pytest.mark.asyncio
async def test_j_does_not_go_past_last_page(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        for _ in range(10):
            await pilot.press("j")
        await pilot.pause()
        assert app.page_index == app.num_pages - 1


@pytest.mark.asyncio
async def test_k_does_not_go_before_first_page(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        await pilot.press("k")
        await pilot.pause()
        assert app.page_index == 0


# --- Goto ---


@pytest.mark.asyncio
async def test_goto_jumps_to_correct_page(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        await pilot.press("g")
        await pilot.press("4")
        await pilot.press("enter")
        await pilot.pause()
        assert app.page_index == 3


@pytest.mark.asyncio
async def test_goto_ignores_out_of_range_page(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        await pilot.press("g")
        for ch in "999":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert app.page_index == 0


# --- Search ---


@pytest.mark.asyncio
async def test_search_finds_correct_page(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        await pilot.press("slash")
        for ch in "date":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert app.page_index == 3
        assert len(app.highlight_rects) > 0


@pytest.mark.asyncio
async def test_search_wraps_around_document(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        app.page_index = 4
        app.render_page()
        await pilot.pause()

        await pilot.press("slash")
        for ch in "apple":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert app.page_index == 0


@pytest.mark.asyncio
async def test_search_no_match_does_not_crash(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        await pilot.press("slash")
        for ch in "nonexistentword":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert app.highlight_page is None


@pytest.mark.asyncio
async def test_search_multi_word_with_space(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        await pilot.press("slash")
        for ch in "page 4":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert app.page_index == 3


@pytest.mark.asyncio
async def test_search_highlights_all_occurrences_on_page(repeated_word_pdf):
    app = PdshlApp(repeated_word_pdf)
    async with app.run_test() as pilot:
        await pilot.press("slash")
        for ch in "cell":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.highlight_rects) == 4


# --- Escape ---


@pytest.mark.asyncio
async def test_escape_clears_highlight_in_normal_mode(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        await pilot.press("slash")
        for ch in "date":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.highlight_rects) > 0

        await pilot.press("escape")
        await pilot.pause()
        assert app.highlight_rects == []
        assert app.highlight_page is None


@pytest.mark.asyncio
async def test_escape_cancels_mid_typing_without_changing_page(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        await pilot.press("g")
        await pilot.press("5")
        await pilot.press("escape")
        await pilot.pause()
        assert app.mode == "normal"
        assert app.page_index == 0


# --- Prerendering ---


@pytest.mark.asyncio
async def test_prerender_cache_populates_neighbor(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test():
        await asyncio.sleep(0.5)
        assert 1 in app.image_cache


@pytest.mark.asyncio
async def test_cached_render_is_faster_than_uncached(sample_pdf):
    import time

    app = PdshlApp(sample_pdf)
    async with app.run_test():
        await asyncio.sleep(0.5)
        assert 1 in app.image_cache

        start = time.perf_counter()
        app.get_rendered_page(1)
        cached_time = time.perf_counter() - start

        start = time.perf_counter()
        app.get_rendered_page(4)
        uncached_time = time.perf_counter() - start

        assert cached_time < uncached_time


# --- Zoom ---


@pytest.mark.asyncio
async def test_fit_modes_cycle_and_allow_scrolling(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        assert app.view_mode == "fit-page"

        await pilot.press("f")
        assert app.view_mode == "fit-width"

        await pilot.press("ctrl+d")
        await pilot.pause()
        page_scroll = app.query_one("#page-scroll")
        assert page_scroll.scroll_y > 0

        await pilot.press("f")
        assert app.view_mode == "actual-size"
        await pilot.press("f")
        assert app.view_mode == "fit-page"


@pytest.mark.asyncio
async def test_zoom_in_increases_image_size(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test():
        size_before = app.query_one("#page-image").image.size
        app.action_zoom_in()
        await asyncio.sleep(0.3)  # debounce window
        size_after = app.query_one("#page-image").image.size
        assert size_after[0] > size_before[0]
        assert size_after[1] > size_before[1]


@pytest.mark.asyncio
async def test_zoom_via_character_detection(sample_pdf):
    """Zoom is triggered by the typed CHARACTER, not a specific key name,
    since terminals report punctuation keys inconsistently."""
    from textual.events import Key

    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        initial_zoom = app.zoom
        app.post_message(Key(key="some_unusual_name", character="+"))
        await pilot.pause()
        assert app.zoom == initial_zoom + 0.25


@pytest.mark.asyncio
async def test_zoom_rapid_presses_settle_on_final_value(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test():
        initial_zoom = app.zoom
        app.action_zoom_in()
        app.action_zoom_in()
        app.action_zoom_in()
        await asyncio.sleep(0.3)
        assert app.zoom == min(initial_zoom + 0.75, 4.0)


# --- Color inversion ---


@pytest.mark.asyncio
async def test_invert_colors_flips_pixels(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test():
        img_before = app.query_one("#page-image").image
        corner_before = img_before.getpixel((0, 0))

        app.action_toggle_invert()
        img_after = app.query_one("#page-image").image
        corner_after = img_after.getpixel((0, 0))

        assert corner_before != corner_after
        assert app.invert_colors is True

        app.action_toggle_invert()
        assert app.invert_colors is False


# --- Page-slide animation ---


@pytest.mark.asyncio
async def test_animation_produces_correctly_sized_frames_and_lands_correctly(
    sample_pdf,
):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        image_widget = app.query_one("#page-image")
        widget_class = type(image_widget)
        original_property = (
            widget_class.image
        )  # save the REAL class property to restore after
        frames_seen = []

        def spy_setter(self, value):
            if value is not None:
                frames_seen.append(value.size)
            original_property.fset(self, value)

        try:
            widget_class.image = property(original_property.fget, spy_setter)

            await pilot.press("j")
            await asyncio.sleep(0.5)

            assert app.page_index == 1
            assert len(frames_seen) >= 8
            real_size = app.get_rendered_page(1).size
            assert all(size == real_size for size in frames_seen)
        finally:
            # Always restore the original class property, even if an assertion
            # above fails — otherwise this patch leaks into every test that
            # runs after this one, since we modified the CLASS, not just this
            # one instance.
            widget_class.image = original_property


@pytest.mark.asyncio
async def test_animation_does_not_break_state_under_rapid_presses(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        for _ in range(3):
            await pilot.press("j")
        await asyncio.sleep(1.0)
        assert (
            app.page_index == 3
        )  # each animation completes in sequence, none skipped/corrupted


# --- Save highlight (never modifies the original file) ---


@pytest.mark.asyncio
async def test_save_highlight_creates_new_file_without_touching_original(sample_pdf):
    import hashlib

    with open(sample_pdf, "rb") as f:
        original_hash_before = hashlib.md5(f.read()).hexdigest()

    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        await pilot.press("slash")
        for ch in "date":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()

        await pilot.press("h")
        await pilot.pause()

    with open(sample_pdf, "rb") as f:
        original_hash_after = hashlib.md5(f.read()).hexdigest()
    assert original_hash_before == original_hash_after, (
        "original file must never be modified"
    )

    base, ext = os.path.splitext(sample_pdf)
    annotated_path = f"{base}_annotated{ext}"
    assert os.path.exists(annotated_path)

    doc = fitz.open(annotated_path)
    page = doc[
        3
    ]  # keep a reference alive — annotation objects depend on their parent page not being garbage collected
    annots = list(page.annots())
    assert len(annots) == 1
    assert annots[0].type[1] == "Highlight"


@pytest.mark.asyncio
async def test_save_highlight_with_nothing_to_save_does_not_create_file(sample_pdf):
    app = PdshlApp(sample_pdf)
    async with app.run_test() as pilot:
        await pilot.press("h")
        await pilot.pause()
        status = app.query_one("#status")
        assert "no active highlight" in status.content

    base, ext = os.path.splitext(sample_pdf)
    annotated_path = f"{base}_annotated{ext}"
    assert not os.path.exists(annotated_path)
