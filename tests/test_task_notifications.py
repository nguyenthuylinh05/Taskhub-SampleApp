"""Tests for task-assignment email scheduling and SMTP delivery."""

from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import app.services.email as email_service
import app.services.task as task_service
import pytest
import redis
from app.core import database
from app.core import redis as redis_service
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession


def _enable_notifications(
    monkeypatch: pytest.MonkeyPatch,
    *,
    enabled: bool,
) -> None:
    monkeypatch.setattr(
        task_service,
        "get_settings",
        lambda: SimpleNamespace(EMAIL_NOTIFICATIONS_ENABLED=enabled),
    )


def test_assignment_emails_are_scheduled_only_for_new_assignees(
    client: TestClient,
    register_and_login: Callable[[], tuple[int, dict[str, str]]],
    create_test_workspace: Callable[[dict[str, str]], int],
    create_test_project: Callable[[dict[str, str], int], int],
    add_workspace_member: Callable[[dict[str, str], int, int, str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, owner_headers = register_and_login()
    first_assignee_id, _ = register_and_login()
    second_assignee_id, _ = register_and_login()
    workspace_id = create_test_workspace(owner_headers)
    project_id = create_test_project(owner_headers, workspace_id)
    add_workspace_member(owner_headers, workspace_id, first_assignee_id, "EDITOR")
    add_workspace_member(owner_headers, workspace_id, second_assignee_id, "EDITOR")
    _enable_notifications(monkeypatch, enabled=True)

    sent: list[dict[str, object]] = []

    events: list[str] = []
    original_commit = AsyncSession.commit
    original_invalidation = redis_service.increment_task_list_cache_version

    async def tracked_commit(session: AsyncSession) -> None:
        await original_commit(session)
        events.append("commit")

    async def tracked_invalidation(invalidated_project_id: int) -> None:
        assert invalidated_project_id == project_id
        await original_invalidation(invalidated_project_id)
        events.append("cache")

    def sender(**kwargs: object) -> None:
        events.append("email")
        sent.append(kwargs)

    monkeypatch.setattr(AsyncSession, "commit", tracked_commit)
    monkeypatch.setattr(
        redis_service, "increment_task_list_cache_version", tracked_invalidation
    )
    monkeypatch.setattr(
        task_service,
        "send_task_assignment_email",
        sender,
    )

    tasks_url = f"/api/v1/projects/{project_id}/tasks"
    created = client.post(
        tasks_url,
        headers=owner_headers,
        json={"title": "Assigned task", "assignee_id": first_assignee_id},
    )
    assert created.status_code == 201
    assert events == ["commit", "cache", "email"]
    task_id = created.json()["id"]
    assert len(sent) == 1
    assert sent[0]["recipient_email"].endswith("@example.com")
    assert sent[0]["task_title"] == "Assigned task"
    assert sent[0]["project_name"] == "Task Test Project"

    unrelated_update = client.patch(
        f"/api/v1/tasks/{task_id}",
        headers=owner_headers,
        json={"title": "Renamed task"},
    )
    assert unrelated_update.status_code == 200
    assert len(sent) == 1

    unchanged_assignee = client.patch(
        f"/api/v1/tasks/{task_id}",
        headers=owner_headers,
        json={"assignee_id": first_assignee_id},
    )
    assert unchanged_assignee.status_code == 200
    assert len(sent) == 1

    events.clear()
    changed_assignee = client.patch(
        f"/api/v1/tasks/{task_id}",
        headers=owner_headers,
        json={"assignee_id": second_assignee_id},
    )
    assert changed_assignee.status_code == 200
    assert events == ["commit", "cache", "email"]
    assert len(sent) == 2

    unassigned = client.patch(
        f"/api/v1/tasks/{task_id}",
        headers=owner_headers,
        json={"assignee_id": None},
    )
    assert unassigned.status_code == 200
    assert len(sent) == 2


def test_unassigned_task_does_not_schedule_email(
    client: TestClient,
    register_and_login: Callable[[], tuple[int, dict[str, str]]],
    create_test_workspace: Callable[[dict[str, str]], int],
    create_test_project: Callable[[dict[str, str], int], int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, headers = register_and_login()
    workspace_id = create_test_workspace(headers)
    project_id = create_test_project(headers, workspace_id)
    _enable_notifications(monkeypatch, enabled=True)
    sender = Mock()
    monkeypatch.setattr(task_service, "send_task_assignment_email", sender)

    response = client.post(
        f"/api/v1/projects/{project_id}/tasks",
        headers=headers,
        json={"title": "No assignee"},
    )

    assert response.status_code == 201
    sender.assert_not_called()


def test_disabled_notifications_do_not_schedule_email(
    client: TestClient,
    register_and_login: Callable[[], tuple[int, dict[str, str]]],
    create_test_workspace: Callable[[dict[str, str]], int],
    create_test_project: Callable[[dict[str, str], int], int],
    add_workspace_member: Callable[[dict[str, str], int, int, str], None],
    task_cache_redis: redis.Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, owner_headers = register_and_login()
    assignee_id, _ = register_and_login()
    workspace_id = create_test_workspace(owner_headers)
    project_id = create_test_project(owner_headers, workspace_id)
    add_workspace_member(owner_headers, workspace_id, assignee_id, "EDITOR")
    _enable_notifications(monkeypatch, enabled=False)
    sender = Mock()
    monkeypatch.setattr(task_service, "send_task_assignment_email", sender)
    version_key = f"task-list:project:{project_id}:version"
    before = int(task_cache_redis.get(version_key) or "0")

    response = client.post(
        f"/api/v1/projects/{project_id}/tasks",
        headers=owner_headers,
        json={"title": "Notifications off", "assignee_id": assignee_id},
    )

    assert response.status_code == 201
    sender.assert_not_called()
    assert task_cache_redis.get(version_key) == str(before + 1)
    persisted = client.get(
        f"/api/v1/projects/{project_id}/tasks", headers=owner_headers
    )
    assert persisted.status_code == 200
    assert persisted.json()["items"][0]["assignee_id"] == assignee_id


@pytest.mark.parametrize("failure_scope", ["project", "batch"])
def test_failed_cache_invalidation_preserves_committed_assignment_and_email(
    client: TestClient,
    register_and_login: Callable[[], tuple[int, dict[str, str]]],
    create_test_workspace: Callable[[dict[str, str]], int],
    create_test_project: Callable[[dict[str, str], int], int],
    add_workspace_member: Callable[[dict[str, str], int, int, str], None],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_scope: str,
) -> None:
    _, owner_headers = register_and_login()
    assignee_id, _ = register_and_login()
    workspace_id = create_test_workspace(owner_headers)
    project_id = create_test_project(owner_headers, workspace_id)
    add_workspace_member(owner_headers, workspace_id, assignee_id, "EDITOR")
    _enable_notifications(monkeypatch, enabled=True)

    events: list[str] = []
    original_commit = AsyncSession.commit
    original_rollback = AsyncSession.rollback

    async def tracked_commit(session: AsyncSession) -> None:
        await original_commit(session)
        events.append("commit")

    async def tracked_rollback(session: AsyncSession) -> None:
        events.append("rollback")
        await original_rollback(session)

    async def fail_invalidation(invalidated_project_id: int) -> None:
        assert invalidated_project_id == project_id
        events.append("cache failure")
        raise TimeoutError("private cache diagnostic")

    async def fail_batch_invalidation(session: AsyncSession) -> None:
        events.append("cache failure")
        raise RuntimeError("private cache diagnostic")

    sender = Mock(side_effect=lambda **kwargs: events.append("email"))
    monkeypatch.setattr(task_service, "send_task_assignment_email", sender)
    monkeypatch.setattr(AsyncSession, "commit", tracked_commit)
    monkeypatch.setattr(AsyncSession, "rollback", tracked_rollback)

    tasks_url = f"/api/v1/projects/{project_id}/tasks"
    with monkeypatch.context() as cache_patch:
        if failure_scope == "project":
            cache_patch.setattr(
                redis_service, "increment_task_list_cache_version", fail_invalidation
            )
            expected_error = "TimeoutError"
        else:
            cache_patch.setattr(
                database,
                "invalidate_registered_project_cache_versions",
                fail_batch_invalidation,
            )
            expected_error = "RuntimeError"
        created = client.post(
            tasks_url,
            headers=owner_headers,
            json={
                "title": "Assigned despite Redis failure",
                "assignee_id": assignee_id,
            },
        )

    assert created.status_code == 201
    assert events == ["commit", "cache failure", "email"]
    cache_logs = [record for record in caplog.records if record.name == "taskhub.cache"]
    assert len(cache_logs) == 1
    assert f"error_type={expected_error}" in cache_logs[0].getMessage()
    assert "private cache diagnostic" not in caplog.text
    assert cache_logs[0].exc_info is None
    sender.assert_called_once()
    assert sender.call_args.kwargs["task_id"] == created.json()["id"]
    persisted = client.get(tasks_url, headers=owner_headers)
    assert persisted.status_code == 200
    assert persisted.json()["items"][0]["id"] == created.json()["id"]
    assert persisted.json()["items"][0]["assignee_id"] == assignee_id


def test_failed_assignment_commit_rolls_back_without_email_or_cache_bump(
    client: TestClient,
    register_and_login: Callable[[], tuple[int, dict[str, str]]],
    create_test_workspace: Callable[[dict[str, str]], int],
    create_test_project: Callable[[dict[str, str], int], int],
    add_workspace_member: Callable[[dict[str, str], int, int, str], None],
    task_cache_redis: redis.Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, owner_headers = register_and_login()
    assignee_id, _ = register_and_login()
    workspace_id = create_test_workspace(owner_headers)
    project_id = create_test_project(owner_headers, workspace_id)
    add_workspace_member(owner_headers, workspace_id, assignee_id, "EDITOR")
    _enable_notifications(monkeypatch, enabled=True)
    sender = Mock()
    monkeypatch.setattr(task_service, "send_task_assignment_email", sender)
    invalidate = AsyncMock(wraps=redis_service.increment_task_list_cache_version)
    monkeypatch.setattr(redis_service, "increment_task_list_cache_version", invalidate)
    version_key = f"task-list:project:{project_id}:version"
    version_before = task_cache_redis.get(version_key)
    tasks_url = f"/api/v1/projects/{project_id}/tasks"
    original_rollback = AsyncSession.rollback
    rolled_back = False

    async def fail_commit(session: AsyncSession) -> None:
        raise RuntimeError("assignment commit failed")

    async def tracked_rollback(session: AsyncSession) -> None:
        nonlocal rolled_back
        await original_rollback(session)
        rolled_back = True

    with monkeypatch.context() as commit_patch:
        commit_patch.setattr(AsyncSession, "commit", fail_commit)
        commit_patch.setattr(AsyncSession, "rollback", tracked_rollback)
        with pytest.raises(RuntimeError, match="assignment commit failed"):
            client.post(
                tasks_url,
                headers=owner_headers,
                json={"title": "Rolled back", "assignee_id": assignee_id},
            )

    assert rolled_back
    sender.assert_not_called()
    invalidate.assert_not_awaited()
    assert task_cache_redis.get(version_key) == version_before
    assert client.get(tasks_url, headers=owner_headers).json()["items"] == []


def test_smtp_sender_sends_assignment_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = SimpleNamespace(
        EMAIL_NOTIFICATIONS_ENABLED=True,
        SMTP_HOST="smtp.example.test",
        SMTP_PORT=587,
        SMTP_SENDER_EMAIL="TaskHub <tasks@example.test>",
        SMTP_USE_SSL=False,
        SMTP_USE_STARTTLS=True,
        SMTP_USERNAME="mailer",
        SMTP_PASSWORD=SimpleNamespace(get_secret_value=lambda: "secret"),
    )
    monkeypatch.setattr(email_service, "get_settings", lambda: settings)
    smtp = Mock()
    smtp_context = Mock()
    smtp_context.__enter__ = Mock(return_value=smtp)
    smtp_context.__exit__ = Mock(return_value=False)
    smtp_factory = Mock(return_value=smtp_context)
    monkeypatch.setattr(email_service.smtplib, "SMTP", smtp_factory)

    email_service.send_task_assignment_email(
        "assignee@example.test",
        "Prepare release",
        "Mobile App",
        42,
    )

    smtp_factory.assert_called_once_with("smtp.example.test", 587, timeout=10)
    smtp.starttls.assert_called_once()
    smtp.login.assert_called_once_with("mailer", "secret")
    sent_message = smtp.send_message.call_args.args[0]
    assert sent_message["To"] == "assignee@example.test"
    assert "Prepare release" in sent_message.get_content()
    assert "Mobile App" in sent_message.get_content()
    assert "secret" not in sent_message.as_string()


def test_smtp_failure_is_swallowed_and_does_not_escape_background_task(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = SimpleNamespace(
        EMAIL_NOTIFICATIONS_ENABLED=True,
        SMTP_HOST="smtp.example.test",
        SMTP_PORT=587,
        SMTP_SENDER_EMAIL="tasks@example.test",
        SMTP_USE_SSL=False,
        SMTP_USE_STARTTLS=False,
        SMTP_USERNAME=None,
        SMTP_PASSWORD=None,
    )
    monkeypatch.setattr(email_service, "get_settings", lambda: settings)
    monkeypatch.setattr(
        email_service.smtplib,
        "SMTP",
        Mock(side_effect=OSError("private SMTP diagnostic")),
    )

    # The sender catches delivery errors so a post-commit background task
    # cannot change the successful API response or roll back the DB operation.
    email_service.send_task_assignment_email(
        "assignee@example.test",
        "Prepare release",
        "Mobile App",
        42,
    )
    assert "error_type=OSError" in caplog.text
    assert "private SMTP diagnostic" not in caplog.text


def test_invalid_subject_logs_exception_type_without_details(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = SimpleNamespace(
        EMAIL_NOTIFICATIONS_ENABLED=True,
        SMTP_HOST="smtp.example.test",
    )
    monkeypatch.setattr(email_service, "get_settings", lambda: settings)
    smtp = Mock()
    monkeypatch.setattr(email_service.smtplib, "SMTP", smtp)

    email_service.send_task_assignment_email(
        "assignee@example.test",
        "Title\nprivate title text",
        "Mobile App",
        42,
    )

    smtp.assert_not_called()
    assert "task_id=42 error_type=ValueError" in caplog.text
    assert "private title text" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_smtp_failure_does_not_fail_task_assignment_request(
    client: TestClient,
    register_and_login: Callable[[], tuple[int, dict[str, str]]],
    create_test_workspace: Callable[[dict[str, str]], int],
    create_test_project: Callable[[dict[str, str], int], int],
    add_workspace_member: Callable[[dict[str, str], int, int, str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, owner_headers = register_and_login()
    assignee_id, _ = register_and_login()
    workspace_id = create_test_workspace(owner_headers)
    project_id = create_test_project(owner_headers, workspace_id)
    add_workspace_member(owner_headers, workspace_id, assignee_id, "EDITOR")
    _enable_notifications(monkeypatch, enabled=True)
    monkeypatch.setattr(
        email_service,
        "get_settings",
        lambda: SimpleNamespace(
            EMAIL_NOTIFICATIONS_ENABLED=True,
            SMTP_HOST="smtp.example.test",
            SMTP_PORT=587,
            SMTP_SENDER_EMAIL="tasks@example.test",
            SMTP_USE_SSL=False,
            SMTP_USE_STARTTLS=False,
            SMTP_USERNAME=None,
            SMTP_PASSWORD=None,
        ),
    )
    monkeypatch.setattr(
        email_service.smtplib,
        "SMTP",
        Mock(side_effect=OSError("private SMTP diagnostic")),
    )

    response = client.post(
        f"/api/v1/projects/{project_id}/tasks",
        headers=owner_headers,
        json={"title": "SMTP unavailable", "assignee_id": assignee_id},
    )

    assert response.status_code == 201
    assert response.json()["assignee_id"] == assignee_id
