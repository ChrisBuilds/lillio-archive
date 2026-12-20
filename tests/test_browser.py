from datetime import date

from lillio_archive.browser import (
    IGNORABLE_REQUEST_HOSTS,
    LOAD_MORE_PATTERN,
    LillioBrowser,
    authoritative_activity_date,
    fully_archived_page,
    parse_activity_date,
)
from lillio_archive.config import Config


def test_load_more_pattern_matches_known_feed_control() -> None:
    assert LOAD_MORE_PATTERN.search("Load More")
    assert LOAD_MORE_PATTERN.search("Show older activities")


def test_load_more_pattern_rejects_unrelated_controls() -> None:
    assert not LOAD_MORE_PATTERN.search("Message Center")


def test_parse_activity_date_with_explicit_year() -> None:
    assert parse_activity_date("Dec 5th, 2024") == "2024-12-05"


def test_parse_activity_date_infers_recent_year() -> None:
    assert parse_activity_date("Jun 9th", date(2026, 6, 10)) == "2026-06-09"
    assert parse_activity_date("Jun 23rd", date(2026, 6, 10)) == "2025-06-23"
    assert parse_activity_date("Dec 20th", date(2026, 1, 10)) == "2025-12-20"


def test_known_third_party_diagnostic_hosts_are_ignorable() -> None:
    assert "analytics.google.com" in IGNORABLE_REQUEST_HOSTS
    assert "api-iam.intercom.io" in IGNORABLE_REQUEST_HOSTS


def test_authoritative_activity_date_prefers_list_date() -> None:
    assert (
        authoritative_activity_date(
            {
                "id": 123,
                "list_date": "2025-12-23T07:20:00.000-05:00",
                "created_at": "2025-12-24T12:20:34.121-05:00",
            }
        )
        == "2025-12-23"
    )


def test_authoritative_activity_date_falls_back_to_created_at() -> None:
    assert (
        authoritative_activity_date(
            {
                "id": 123,
                "list_date": None,
                "created_at": "2025-06-23T09:48:04.267-04:00",
            }
        )
        == "2025-06-23"
    )


def test_archived_page_requires_every_media_item() -> None:
    archived = {"1:image", "2:video", "3:image"}
    assert fully_archived_page({"1:image", "2:video"}, archived)
    assert not fully_archived_page({"1:image", "4:image"}, archived)
    assert not fully_archived_page(set(), archived)


def test_record_journal_payload_maps_activity_ids_to_explicit_dates() -> None:
    browser = LillioBrowser(Config())
    count = browser._record_journal_payload(
        {
            "intervals": {
                "December, 2025": [
                    {
                        "activity": {
                            "id": 100101,
                            "list_date": "2025-12-23T07:20:00.000-05:00",
                            "created_at": "2025-12-23T12:20:34.121-05:00",
                        }
                    }
                ],
                "June, 2025": [
                    {
                        "activity": {
                            "id": 100102,
                            "list_date": None,
                            "created_at": "2025-06-23T09:48:04.267-04:00",
                        }
                    }
                ],
            }
        }
    )
    assert count == 2
    assert authoritative_activity_date(browser._activities["100101"]) == "2025-12-23"
    assert authoritative_activity_date(browser._activities["100102"]) == "2025-06-23"


def test_headless_root_login_requests_visible_fallback() -> None:
    from unittest.mock import MagicMock

    import pytest

    browser = LillioBrowser(Config(browser_mode="headless"))
    page = MagicMock()
    page.url = "https://example.test/"
    page.title.return_value = "Lillio - Log In"
    browser.page = page
    with pytest.raises(RuntimeError, match="^authentication_required$"):
        browser.wait_for_authenticated_feed()


def test_password_form_detected_without_login_url_or_title() -> None:
    from unittest.mock import MagicMock

    browser = LillioBrowser(Config())
    page = MagicMock()
    page.url = "https://example.test/"
    page.title.return_value = "Welcome"
    page.locator.return_value.first.is_visible.return_value = True
    browser.page = page
    assert browser._is_login_page()
    page.locator.return_value.first.is_visible.return_value = False
    assert not browser._is_login_page()
    page.url = "https://example.test/login"
    assert browser._is_login_page()


def test_visible_login_waits_for_feed_without_stdin() -> None:
    from unittest.mock import MagicMock

    browser = LillioBrowser(Config(browser_mode="visible"))
    page = MagicMock()
    page.url = "https://example.test/"
    page.title.return_value = "Lillio - Log In"
    page.get_by_role.return_value.count.return_value = 0
    page.locator.return_value.count.side_effect = [0, 1, 1]
    browser.page = page
    browser.wait_for_authenticated_feed()
    page.wait_for_timeout.assert_called_once_with(500)
    page.locator.return_value.first.wait_for.assert_called_once()


def test_visible_sign_in_timeout_is_bounded() -> None:
    from unittest.mock import MagicMock, patch

    import pytest

    browser = LillioBrowser(Config(browser_mode="visible"))
    page = MagicMock()
    page.url = "https://example.test/login"
    page.get_by_role.return_value.count.return_value = 0
    page.locator.return_value.count.return_value = 0
    browser.page = page
    with (
        patch("lillio_archive.browser.time.monotonic", side_effect=[0, 601]),
        pytest.raises(RuntimeError, match="Timed out waiting"),
    ):
        browser.wait_for_authenticated_feed()


def test_synthetic_chromium_feed(tmp_path):
    import os

    import pytest
    from playwright.sync_api import sync_playwright

    if os.getenv("LILLIO_TEST_BROWSER") != "1":
        pytest.skip("Optional Chromium integration")
    browser = LillioBrowser(
        Config(profile_dir=tmp_path / "profile", base_url="https://example.test/")
    )
    with sync_playwright() as pw:
        chromium = pw.chromium.launch()
        try:
            browser.page = chromium.new_page(offline=True)
            browser.page.set_content("""
              <div class="activity-modal" id="activity-1-modal" data-type="image"></div>
              <button class="more-images-btn">Load more</button>
              <script>
                document.querySelector('button').onclick=function(){
                  const row=document.querySelector('div').cloneNode(true);
                  row.id='activity-2-modal'; row.dataset.type='video';
                  document.body.append(row); this.hidden=true;
                }
              </script>""")
            browser._record_journal_payload(
                {
                    "intervals": {
                        "month": [
                            {"activity": {"id": i, "list_date": "2025-05-01"}}
                            for i in [1, 2]
                        ]
                    }
                }
            )
            assert browser.expand_feed(archived_source_keys={"1:image"}) == 0
            assert browser.expand_feed() == 1
            items = browser.discover_media()
            assert [i.source_key for i in items] == ["1:image", "2:video"]
            assert all(i.activity_date_source == "journal_api" for i in items)
        finally:
            chromium.close()
