"""SF-CR-01: isolated LinkedIn identity/Apply regressions; no browser or network."""

from pathlib import Path
from unittest.mock import Mock

from jolt import linkedin_capture as capture


def _traditional_capture(monkeypatch, tmp_path: Path, clicks, identities):
    page = Mock()
    page.content.return_value = "<div>synthetic detail</div>"
    card_items = [Mock(job_id=str(i + 1), label=f"Job {i + 1}") for i in range(len(clicks))]
    cards = Mock()
    cards.count.return_value = len(card_items)
    cards.nth.side_effect = card_items.__getitem__
    monkeypatch.setattr(capture, "_virtualized_card_title", lambda card: "")
    monkeypatch.setattr(capture, "safe_text", lambda node: node.label)
    monkeypatch.setattr(capture, "extract_listing_metadata", lambda text: (False, ""))
    monkeypatch.setattr(capture.multipage_capture, "_title_link", lambda card: card)
    monkeypatch.setattr(
        capture.multipage_capture,
        "_card_identity",
        lambda card, link: (card.job_id, f"https://www.linkedin.com/jobs/view/{card.job_id}/"),
    )
    monkeypatch.setattr(capture.multipage_capture, "_first_existing", lambda *args: None)
    monkeypatch.setattr(
        capture.multipage_capture, "_detail_description", lambda page: "Synthetic description"
    )
    monkeypatch.setattr(capture, "_click_with_one_retry", Mock(side_effect=clicks))
    monkeypatch.setattr(capture, "wait_for_expected_detail", Mock(side_effect=identities))
    easy = Mock(return_value=False)
    apply = Mock(return_value="https://careers.example.test/job/1")
    monkeypatch.setattr(capture, "_observe_easy_apply", easy)
    monkeypatch.setattr(capture, "_visible_external_apply_url", apply)
    result = capture.capture_page_cards(
        page,
        cards,
        page_number=1,
        remaining=len(card_items),
        evidence_dir=tmp_path,
        seen=set(),
        skipped=[],
        metrics=capture.RetryMetrics(),
    )
    return result, page, easy, apply


def test_first_failed_listing_has_no_apply_metadata(monkeypatch, tmp_path):
    result, page, easy, apply = _traditional_capture(monkeypatch, tmp_path, [False], [])
    assert len(result) == 1
    assert result[0].identity_verified is False
    assert "timed out" in result[0].verification_reason
    assert result[0].easy_apply_available is None
    assert result[0].application_url == ""
    easy.assert_not_called()
    apply.assert_not_called()
    page.content.assert_not_called()


def test_failed_listing_cannot_inherit_previous_verified_metadata(monkeypatch, tmp_path):
    result, page, easy, apply = _traditional_capture(monkeypatch, tmp_path, [True, False], [True])
    assert [card.source_job_id for card in result] == ["1", "2"]
    first, failed = result
    assert first.identity_verified is True
    assert first.easy_apply_available is False
    assert first.application_url == "https://careers.example.test/job/1"
    assert failed.identity_verified is False
    assert failed.easy_apply_available is None
    assert failed.application_url == ""
    assert failed.detail_html == failed.description == ""
    easy.assert_called_once_with(page)
    apply.assert_called_once_with(page)
    page.content.assert_called_once_with()


def test_mismatched_identity_does_not_read_apply_metadata(monkeypatch, tmp_path):
    result, page, easy, apply = _traditional_capture(monkeypatch, tmp_path, [True], [False])
    assert result[0].identity_verified is False
    assert result[0].easy_apply_available is None
    assert result[0].application_url == ""
    assert result[0].detail_html == result[0].description == ""
    easy.assert_not_called()
    apply.assert_not_called()
    page.content.assert_not_called()


def test_verified_listing_keeps_legitimate_read_only_metadata(monkeypatch, tmp_path):
    result, page, easy, apply = _traditional_capture(monkeypatch, tmp_path, [True], [True])
    assert result[0].identity_verified is True
    assert result[0].easy_apply_available is False
    assert result[0].application_url == "https://careers.example.test/job/1"
    assert result[0].description == "Synthetic description"
    easy.assert_called_once_with(page)
    apply.assert_called_once_with(page)


def test_apply_button_without_href_is_not_clicked():
    page = Mock()
    empty = Mock()
    empty.count.return_value = 0
    button = Mock()
    button.count.return_value = 1
    button.nth.return_value = button
    button.first = button
    button.is_visible.return_value = True
    button.get_attribute.return_value = "Apply on company website"
    button.inner_text.return_value = "Apply"
    page.locator.side_effect = lambda selector: button if selector.startswith("button") else empty
    assert capture._visible_external_apply_url(page) == ""
    button.click.assert_not_called()
    page.expect_popup.assert_not_called()
    page.goto.assert_not_called()


def test_visible_external_href_after_hidden_anchor_is_read_without_click():
    page = Mock()
    links = Mock()
    hidden, visible = Mock(), Mock()
    hidden.is_visible.return_value = False
    visible.is_visible.return_value = True
    visible.get_attribute.return_value = "https://careers.example.test/job/2"
    links.count.return_value = 2
    links.nth.side_effect = [hidden, visible]
    page.locator.return_value = links
    assert capture._visible_external_apply_url(page) == "https://careers.example.test/job/2"
    hidden.get_attribute.assert_not_called()
    visible.get_attribute.assert_called_once_with("href")
    hidden.click.assert_not_called()
    visible.click.assert_not_called()
    page.expect_popup.assert_not_called()


def test_easy_apply_observation_does_not_click():
    page = Mock()
    empty, button, matches = Mock(), Mock(), Mock()
    empty.count.return_value = 0
    matches.count.return_value = 1
    matches.nth.return_value = button
    button.is_visible.return_value = True
    button.get_attribute.return_value = "Solicitud sencilla"
    button.inner_text.return_value = "Solicitud sencilla"
    page.locator.side_effect = lambda selector: matches if selector.startswith("button") else empty
    assert capture._observe_easy_apply(page) is True
    button.click.assert_not_called()
    page.expect_popup.assert_not_called()


def test_virtualized_verified_capture_is_preserved(monkeypatch, tmp_path):
    page, card, cards = Mock(), Mock(), Mock()
    page.url = "https://www.linkedin.com/jobs/search/"
    page.content.return_value = "<div>virtualized detail</div>"
    cards.count.return_value = 1
    cards.nth.return_value = card
    monkeypatch.setattr(capture, "safe_text", lambda node: "Virtualized job")
    monkeypatch.setattr(capture, "extract_listing_metadata", lambda text: (False, ""))
    monkeypatch.setattr(capture, "_virtualized_card_title", lambda card: "Virtualized job")
    monkeypatch.setattr(capture, "extract_job_id", lambda url: "")
    monkeypatch.setattr(capture, "_click_virtualized_card", lambda *args: True)
    monkeypatch.setattr(
        capture,
        "_wait_for_virtualized_identity",
        lambda *args, **kwargs: ("3", "https://www.linkedin.com/jobs/view/3/"),
    )
    monkeypatch.setattr(capture, "wait_for_expected_detail", lambda *args: True)
    monkeypatch.setattr(capture, "_virtualized_detail_context", lambda *args: "Synthetic context")
    monkeypatch.setattr(capture, "_virtualized_description", lambda page: "Synthetic description")
    monkeypatch.setattr(capture, "_virtualized_company_location", lambda *args: ("Company", "Vigo"))
    monkeypatch.setattr(capture.multipage_capture, "_detail_company", lambda page: "")
    monkeypatch.setattr(capture.multipage_capture, "_detail_location", lambda page: "")
    easy = Mock(return_value=False)
    apply = Mock(return_value="https://careers.example.test/job/3")
    monkeypatch.setattr(capture, "_observe_easy_apply", easy)
    monkeypatch.setattr(capture, "_visible_external_apply_url", apply)
    result = capture.capture_page_cards(
        page,
        cards,
        page_number=1,
        remaining=1,
        evidence_dir=tmp_path,
        seen=set(),
        skipped=[],
        metrics=capture.RetryMetrics(),
    )
    assert result[0].identity_verified is True
    assert result[0].source_job_id == "3"
    assert result[0].application_url == "https://careers.example.test/job/3"
    easy.assert_called_once_with(page)
    apply.assert_called_once_with(page)
