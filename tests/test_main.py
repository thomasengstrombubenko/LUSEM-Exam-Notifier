from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from icalendar import Calendar, Event

import main


def make_event(description: str, start: date | datetime, summary: str = "Course summary") -> Event:
    event = Event()
    event.add("summary", summary)
    event.add("description", description)
    event.add("dtstart", start)
    return event


def make_calendar(*events: Event) -> bytes:
    calendar = Calendar()
    for event in events:
        calendar.add_component(event)
    return calendar.to_ical()


def test_load_configured_feeds_uses_ics_url_when_file_is_missing(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(main, "ICS_URL", "https://example.com/exams.ics")

    assert main.load_configured_feeds(tmp_path / "feeds.txt") == [
        ("ICS_URL", "https://example.com/exams.ics")
    ]


def test_load_configured_feeds_prefers_feeds_file(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "ICS_URL", "https://example.com/exams.ics")
    feed_file = tmp_path / "feeds.txt"
    feed_file.write_text("course https://example.com/course.ics\n", encoding="utf-8")

    assert main.load_configured_feeds(feed_file) == [
        ("course", "https://example.com/course.ics")
    ]


def test_load_configured_feeds_requires_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "ICS_URL", None)

    with pytest.raises(RuntimeError, match="No calendar feeds configured"):
        main.load_configured_feeds(tmp_path / "feeds.txt")


def test_parse_exam_extracts_course_module_kind_and_local_start():
    start = datetime(2026, 6, 1, 9, tzinfo=timezone.utc)
    event = make_event(
        "SYSB23-26H\nModule A, skriftlig tentamen",
        start,
    )

    exam = main.parse_exam(event)

    assert exam == main.Exam(
        course="SYSB23",
        module="Module A",
        kind="skriftlig tentamen",
        start=start.astimezone(main.TZ),
    )


def test_parse_exam_uses_summary_when_description_has_no_course_code():
    event = make_event(
        "Module B, muntlig tentamen",
        datetime(2026, 6, 1, 9, tzinfo=timezone.utc),
        summary="Alternative course name",
    )

    exam = main.parse_exam(event)

    assert exam is not None
    assert exam.course == "Alternative course name"


@pytest.mark.parametrize(
    "event",
    [
        make_event(
            "Module A, föreläsning",
            datetime(2026, 6, 1, 9, tzinfo=timezone.utc),
        ),
        make_event("Module A, skriftlig tentamen", datetime(2026, 6, 1).date()),
    ],
)
def test_parse_exam_ignores_non_exams_and_all_day_events(event):
    assert main.parse_exam(event) is None


def test_timed_exams_deduplicates_and_sorts_by_start():
    later = make_event(
        "SYSB23-26H\nModule B, tentamen",
        datetime(2026, 6, 2, 9, tzinfo=timezone.utc),
    )
    earlier = make_event(
        "SYSB23-26H\nModule A, tentamen",
        datetime(2026, 6, 1, 9, tzinfo=timezone.utc),
    )

    exams = main.timed_exams(make_calendar(later, earlier, later))

    assert [exam.module for exam in exams] == ["Module A", "Module B"]


def test_registration_window_uses_three_two_and_one_week_offsets():
    start = datetime(2026, 6, 1, 9, tzinfo=main.TZ)

    assert main.registration_window(start) == (
        start - timedelta(weeks=3),
        start - timedelta(weeks=2),
        start - timedelta(weeks=1),
    )


@pytest.mark.parametrize(
    ("kind", "subject_text", "includes_close_date"),
    [
        ("opens", "Anmälan öppen", True),
        ("midway", "stänger om en vecka", True),
        ("closes", "stänger idag", False),
    ],
)
def test_build_email_escapes_module_name_and_formats_close_date(
    kind, subject_text, includes_close_date
):
    exam = main.Exam(
        course="SYSB23",
        module="<Module & A>",
        kind="tentamen",
        start=datetime(2026, 6, 1, 9, tzinfo=main.TZ),
    )
    closes = datetime(2026, 5, 25, 9, tzinfo=main.TZ)

    subject, body = main.build_email(kind, exam, closes)

    assert subject_text in subject
    assert "&lt;Module &amp; A&gt;" in body
    assert "<Module & A>" not in body
    assert ("25 maj 2026" in body) is includes_close_date


def test_send_reminder_creates_named_campaign(monkeypatch):
    exam = main.Exam(
        course="SYSB23",
        module="Module A",
        kind="tentamen",
        start=datetime(2026, 6, 1, 9, tzinfo=main.TZ),
    )
    closes = datetime(2026, 5, 25, 9, tzinfo=main.TZ)
    campaign = SimpleNamespace(id=42, name="opens|SYSB23|Module A|2026-06-01")
    create_campaign = Mock(return_value=campaign)
    monkeypatch.setattr(main.listmonk, "create_campaign", create_campaign)

    result = main.send_reminder("opens", exam, 7, set(), closes)

    assert result is campaign
    create_campaign.assert_called_once()
    kwargs = create_campaign.call_args.kwargs
    assert kwargs["name"] == campaign.name
    assert kwargs["list_ids"] == {7}
    assert kwargs["from_email"] == main.SENDER_EMAIL
    assert kwargs["content_type"] == "html"


def test_send_reminder_skips_existing_campaign(monkeypatch):
    exam = main.Exam(
        course="SYSB23",
        module="Module A",
        kind="tentamen",
        start=datetime(2026, 6, 1, 9, tzinfo=main.TZ),
    )
    name = f"opens|{exam.course}|{exam.module}|{exam.start.date()}"

    def unexpected_campaign_creation(**kwargs):
        pytest.fail("an existing campaign must not be recreated")

    monkeypatch.setattr(main.listmonk, "create_campaign", unexpected_campaign_creation)

    assert main.send_reminder("opens", exam, 7, {name}, exam.start) is None

@pytest.mark.parametrize(
    ("description", "expected_module", "expected_kind"),
    [
        (
            "SYSB23-26H\nDatabaser, skriftlig tentamen\nID 123",
            "Databaser",
            "skriftlig tentamen",
        ),
        (
            "FEKA10-26H\nOrganisation\n"
            "Organisation: skriftlig tentamen\nID 124",
            "Organisation",
            "skriftlig tentamen",
        ),
        (
            "SYSA21-26H\nSystemanalys & modellering\n"
            "Skriftlig salstentamen\nID 125",
            "Systemanalys & modellering",
            "Skriftlig salstentamen",
        ),
        (
            "IBUA51-26H\nIndividuell skriftlig tentamen\nID 126",
            "IBUA51-26H",
            "Individuell skriftlig tentamen",
        ),
    ],
)
def test_parse_exam_explicit_formats(
    description,
    expected_module,
    expected_kind,
):
    event = make_event(
        description,
        datetime(2026, 11, 26, 7, tzinfo=timezone.utc),
        summary="SYSB23",
    )
    event.add("location", "Skrivsal MA 10")

    exam = main.parse_exam(event)

    assert exam is not None
    assert exam.module == expected_module
    assert exam.kind == expected_kind

def test_parse_exam_module_only_format():
    event = make_event(
        "NEKA12-26H\n"
        "Makroekonomisk teori och ekonomisk politik\n"
        "ID 5690912",
        datetime(2027, 1, 13, 13, tzinfo=timezone.utc),
        summary="NEKA12",
    )
    event.add("location", "Skrivsal MA 10")

    exam = main.parse_exam(event)

    assert exam is not None
    assert exam.course == "NEKA12"
    assert exam.module == "Makroekonomisk teori och ekonomisk politik"
    assert exam.kind == "tentamen"

def test_parse_exam_reexam_without_location():
    event = make_event(
        "HARA28-26H\n"
        "Digital re-exam (Inspera), bring your computer.\n"
        "ID 5751854",
        datetime(2026, 12, 4, 7, tzinfo=timezone.utc),
        summary="Omtentamen med föranmälan, HARA28",
    )

    exam = main.parse_exam(event)

    assert exam is not None
    assert exam.course == "HARA28"
    assert exam.kind == "omtentamen"


def fake_run_environment(monkeypatch, exams, failed_feeds):
    """Replace Listmonk and feed fetching so run() can be tested offline."""
    start_campaign = Mock()
    monkeypatch.setattr(main.listmonk, "set_url_base", Mock())
    monkeypatch.setattr(main.listmonk, "login", Mock(return_value=True))
    monkeypatch.setattr(
        main.listmonk, "lists", Mock(return_value=[SimpleNamespace(name="SYSB23", id=7)])
    )
    monkeypatch.setattr(main.listmonk, "campaigns", Mock(return_value=[]))
    monkeypatch.setattr(
        main.listmonk,
        "create_campaign",
        Mock(side_effect=lambda **kwargs: SimpleNamespace(id=1, name=kwargs["name"])),
    )
    monkeypatch.setattr(main.listmonk, "start_campaign", start_campaign)
    monkeypatch.setattr(main, "load_configured_feeds", Mock(return_value=[]))
    monkeypatch.setattr(main, "fetch_all_exams", Mock(return_value=(exams, failed_feeds)))
    return start_campaign


def exam_starting_in(delta, course="SYSB23"):
    """An exam that starts `delta` from now."""
    return main.Exam(
        course=course,
        module="Module A",
        kind="tentamen",
        start=datetime.now(main.TZ) + delta,
    )


def exam_opening_today():
    """An exam whose registration opens today (three weeks before the exam)."""
    return exam_starting_in(timedelta(weeks=3))


def test_run_succeeds_when_all_feeds_work(monkeypatch):
    start_campaign = fake_run_environment(monkeypatch, [exam_opening_today()], [])

    assert main.run() == "1 exams, 1 campaigns started"
    start_campaign.assert_called_once_with(1)


def test_run_sends_reminders_then_fails_when_a_feed_failed(monkeypatch):
    start_campaign = fake_run_environment(monkeypatch, [exam_opening_today()], ["broken"])

    with pytest.raises(RuntimeError, match="these feeds failed: broken"):
        main.run()

    # The working feed's reminder is still sent before the run fails.
    start_campaign.assert_called_once_with(1)


def test_run_names_failed_feeds_when_no_exams_were_parsed(monkeypatch):
    fake_run_environment(monkeypatch, [], ["first", "second"])

    with pytest.raises(RuntimeError, match="failed feeds: first, second"):
        main.run()


def test_run_fails_when_listmonk_login_fails(monkeypatch):
    fake_run_environment(monkeypatch, [exam_opening_today()], [])
    monkeypatch.setattr(main.listmonk, "login", Mock(return_value=False))

    with pytest.raises(RuntimeError, match="listmonk login failed"):
        main.run()


def test_run_fails_when_feeds_contain_no_exams(monkeypatch):
    fake_run_environment(monkeypatch, [], [])

    with pytest.raises(RuntimeError, match="No exams parsed from any feed"):
        main.run()


@pytest.mark.parametrize(
    ("weeks_until_exam", "kind"),
    [(3, "opens"), (2, "midway"), (1, "closes")],
)
def test_run_sends_the_reminder_that_is_due_today(monkeypatch, weeks_until_exam, kind):
    fake_run_environment(monkeypatch, [exam_starting_in(timedelta(weeks=weeks_until_exam))], [])

    main.run()

    name = main.listmonk.create_campaign.call_args.kwargs["name"]
    assert name.startswith(f"{kind}|SYSB23|")


def test_run_sends_nothing_when_no_reminder_is_due_today(monkeypatch):
    start_campaign = fake_run_environment(
        monkeypatch, [exam_starting_in(timedelta(weeks=3, days=1))], []
    )

    assert main.run() == "1 exams, 0 campaigns started"
    start_campaign.assert_not_called()


def test_run_ignores_exams_that_have_already_started(monkeypatch, caplog):
    # NEKA12 has no list, so a warning would show if the past exam were processed.
    start_campaign = fake_run_environment(
        monkeypatch, [exam_starting_in(timedelta(days=-1), course="NEKA12")], []
    )

    assert main.run() == "1 exams, 0 campaigns started"
    start_campaign.assert_not_called()
    assert "NEKA12" not in caplog.text


def test_run_does_not_resend_an_existing_campaign(monkeypatch):
    exam = exam_opening_today()
    start_campaign = fake_run_environment(monkeypatch, [exam], [])
    existing_name = f"opens|{exam.course}|{exam.module}|{exam.start.date()}"
    monkeypatch.setattr(
        main.listmonk, "campaigns", Mock(return_value=[SimpleNamespace(name=existing_name)])
    )

    assert main.run() == "1 exams, 0 campaigns started"
    start_campaign.assert_not_called()


def test_run_skips_and_warns_about_courses_without_a_list(monkeypatch, caplog):
    start_campaign = fake_run_environment(
        monkeypatch, [exam_starting_in(timedelta(weeks=3), course="NEKA12")], []
    )

    assert main.run() == "1 exams, 0 campaigns started"
    start_campaign.assert_not_called()
    assert "No listmonk list for course NEKA12" in caplog.text

def test_run_dry_run_creates_and_sends_nothing(monkeypatch, caplog):
    start_campaign = fake_run_environment(monkeypatch, [exam_opening_today()], [])
    caplog.set_level("INFO", logger="exam-notifier")

    assert main.run(dry_run=True) == "1 exams, 1 campaigns would be started (dry run)"
    main.listmonk.create_campaign.assert_not_called()
    start_campaign.assert_not_called()
    assert "Dry run: would start campaign opens|SYSB23|" in caplog.text


def test_run_dry_run_skips_existing_campaigns(monkeypatch):
    exam = exam_opening_today()
    fake_run_environment(monkeypatch, [exam], [])
    monkeypatch.setattr(
        main.listmonk,
        "campaigns",
        Mock(return_value=[SimpleNamespace(name=main.campaign_name("opens", exam))]),
    )

    assert main.run(dry_run=True) == "1 exams, 0 campaigns would be started (dry run)"


def fake_main_environment(monkeypatch):
    """Replace logging, the healthcheck and run() so main() can be tested on its own."""
    run = Mock(return_value="summary")
    ping = Mock()
    monkeypatch.setattr(main, "setup_logging", Mock())
    monkeypatch.setattr(main, "prune_old_logs", Mock())
    monkeypatch.setattr(main, "ping_healthcheck", ping)
    monkeypatch.setattr(main, "run", run)
    return run, ping


def test_main_dry_run_flag_skips_the_healthcheck(monkeypatch):
    run, ping = fake_main_environment(monkeypatch)

    main.main(["--dry-run"])

    run.assert_called_once_with(dry_run=True)
    ping.assert_not_called()


def test_main_without_flags_does_a_real_run(monkeypatch):
    run, ping = fake_main_environment(monkeypatch)

    main.main([])

    run.assert_called_once_with(dry_run=False)
    assert ping.call_count == 2  # /start and success


def test_main_rejects_unknown_options(monkeypatch):
    run, _ = fake_main_environment(monkeypatch)

    with pytest.raises(SystemExit):
        main.main(["--dryrun"])

    run.assert_not_called()
