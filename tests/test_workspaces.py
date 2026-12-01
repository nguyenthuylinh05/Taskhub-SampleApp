from collections.abc import Generator
from typing import TypedDict, cast
from uuid import uuid4

import anyio
import pytest
from app.core.config import settings
from app.core.messages import WORKSPACE_MEMBER_NOT_FOUND
from app.models import Workspace
from app.models.workspace import workspace_members
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool


class RegisteredUser(TypedDict):
    id: int
    email: str
    full_name: str


def register_user(
    client: TestClient,
    cleanup_user: list[int],
) -> RegisteredUser:
    """Register a unique test user."""

    email = f"workspace_{uuid4().hex[:12]}@example.com"

    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "full_name": "Workspace Test User",
            "password": "TestPassword123",
        },
    )

    assert response.status_code == 201

    user_data = response.json()
    cleanup_user.append(user_data["id"])

    return {
        "id": user_data["id"],
        "email": user_data["email"],
        "full_name": user_data["full_name"],
    }


def login_user(client: TestClient, user_data: RegisteredUser) -> str:
    """Login a test user and return the access token."""

    response = client.post(
        "/api/v1/auth/login",
        json={
            "email": user_data["email"],
            "password": "TestPassword123",
        },
    )

    assert response.status_code == 200

    return cast(str, response.json()["access_token"])


def auth_headers(access_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {access_token}"}


@pytest.fixture
def cleanup_workspace(
    cleanup_user: list[int],
) -> Generator[list[int], None, None]:
    """Track and remove workspaces created during tests."""

    workspace_ids: list[int] = []

    yield workspace_ids

    if not workspace_ids:
        return

    async def delete_test_workspaces() -> None:
        test_engine = create_async_engine(
            settings.TEST_DATABASE_URL,
            poolclass=NullPool,
        )

        session_factory = async_sessionmaker(
            test_engine,
            expire_on_commit=False,
        )

        try:
            async with session_factory() as session:
                await session.execute(
                    delete(workspace_members).where(
                        workspace_members.c.workspace_id.in_(workspace_ids),
                    ),
                )

                await session.execute(
                    delete(Workspace).where(
                        Workspace.id.in_(workspace_ids),
                    ),
                )

                await session.commit()
        finally:
            await test_engine.dispose()

    anyio.run(delete_test_workspaces)


def create_workspace(
    client: TestClient,
    access_token: str,
    cleanup_workspace: list[int],
) -> dict[str, object]:
    """Create a workspace and track its ID for cleanup."""

    response = client.post(
        "/api/v1/workspaces",
        headers=auth_headers(access_token),
        json={"name": "Test Workspace"},
    )

    assert response.status_code == 201

    workspace_data = cast(dict[str, object], response.json())
    workspace_id = cast(int, workspace_data["id"])

    cleanup_workspace.append(workspace_id)

    return workspace_data


def test_create_and_get_workspace(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    token = login_user(client, owner)

    workspace = create_workspace(client, token, cleanup_workspace)

    assert workspace["name"] == "Test Workspace"
    assert workspace["owner_id"] == owner["id"]

    response = client.get(
        f"/api/v1/workspaces/{workspace['id']}",
        headers=auth_headers(token),
    )

    assert response.status_code == 200
    assert response.json()["id"] == workspace["id"]

    list_response = client.get(
        "/api/v1/workspaces",
        headers=auth_headers(token),
    )

    assert list_response.status_code == 200

    data = list_response.json()
    assert data["total"] >= 1
    assert data["page"] == 1
    assert data["limit"] == 10
    assert any(item["id"] == workspace["id"] for item in data["items"])


def test_owner_can_update_and_delete_workspace(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    token = login_user(client, owner)

    workspace = create_workspace(client, token, cleanup_workspace)
    workspace_id = workspace["id"]

    update_response = client.patch(
        f"/api/v1/workspaces/{workspace_id}",
        headers=auth_headers(token),
        json={"name": "Updated Workspace"},
    )

    assert update_response.status_code == 200
    assert update_response.json()["name"] == "Updated Workspace"

    delete_response = client.delete(
        f"/api/v1/workspaces/{workspace_id}",
        headers=auth_headers(token),
    )

    assert delete_response.status_code == 204

    cleanup_workspace.remove(cast(int, workspace_id))

    get_response = client.get(
        f"/api/v1/workspaces/{workspace_id}",
        headers=auth_headers(token),
    )

    assert get_response.status_code == 404


def test_owner_can_add_list_and_remove_member(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    member = register_user(client, cleanup_user)

    owner_token = login_user(client, owner)

    workspace = create_workspace(
        client,
        owner_token,
        cleanup_workspace,
    )
    workspace_id = workspace["id"]

    add_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/members",
        headers=auth_headers(owner_token),
        json={
            "user_id": member["id"],
            "role": "EDITOR",
        },
    )

    assert add_response.status_code == 201
    assert add_response.json()["user_id"] == member["id"]
    assert add_response.json()["role"] == "EDITOR"

    list_response = client.get(
        f"/api/v1/workspaces/{workspace_id}/members",
        headers=auth_headers(owner_token),
    )

    assert list_response.status_code == 200

    members = list_response.json()

    assert any(
        item["user_id"] == owner["id"] and item["role"] == "OWNER" for item in members
    )

    assert any(
        item["user_id"] == member["id"] and item["role"] == "EDITOR" for item in members
    )

    remove_response = client.delete(
        f"/api/v1/workspaces/{workspace_id}/members/{member['id']}",
        headers=auth_headers(owner_token),
    )

    assert remove_response.status_code == 204


def test_owner_can_delete_workspace_with_projects(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    """Deleting a workspace must cascade to its projects."""

    owner = register_user(client, cleanup_user)
    token = login_user(client, owner)

    workspace = create_workspace(
        client,
        token,
        cleanup_workspace,
    )
    workspace_id = cast(int, workspace["id"])

    # Arrange: create a project inside the workspace.
    project_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/projects",
        headers=auth_headers(token),
        json={
            "name": "Project Before Workspace Deletion",
        },
    )

    assert project_response.status_code == 201

    # Act: delete the workspace while it still contains a project.
    delete_response = client.delete(
        f"/api/v1/workspaces/{workspace_id}",
        headers=auth_headers(token),
    )

    # Assert: deletion succeeds because the FK uses ON DELETE CASCADE.
    assert delete_response.status_code == 204

    cleanup_workspace.remove(workspace_id)

    # The workspace must no longer be accessible.
    get_response = client.get(
        f"/api/v1/workspaces/{workspace_id}",
        headers=auth_headers(token),
    )

    assert get_response.status_code == 404


def test_viewer_cannot_update_workspace(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    viewer = register_user(client, cleanup_user)

    owner_token = login_user(client, owner)
    viewer_token = login_user(client, viewer)

    workspace = create_workspace(
        client,
        owner_token,
        cleanup_workspace,
    )
    workspace_id = workspace["id"]

    add_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/members",
        headers=auth_headers(owner_token),
        json={
            "user_id": viewer["id"],
            "role": "VIEWER",
        },
    )

    assert add_response.status_code == 201

    response = client.patch(
        f"/api/v1/workspaces/{workspace_id}",
        headers=auth_headers(viewer_token),
        json={"name": "Changed By Viewer"},
    )

    assert response.status_code == 403


def test_editor_cannot_update_workspace(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    editor = register_user(client, cleanup_user)

    owner_token = login_user(client, owner)
    editor_token = login_user(client, editor)

    workspace = create_workspace(
        client,
        owner_token,
        cleanup_workspace,
    )
    workspace_id = workspace["id"]

    add_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/members",
        headers=auth_headers(owner_token),
        json={
            "user_id": editor["id"],
            "role": "EDITOR",
        },
    )

    assert add_response.status_code == 201

    response = client.patch(
        f"/api/v1/workspaces/{workspace_id}",
        headers=auth_headers(editor_token),
        json={"name": "Changed By Editor"},
    )

    assert response.status_code == 403


def test_editor_cannot_manage_workspace_members(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    editor = register_user(client, cleanup_user)
    another_user = register_user(client, cleanup_user)

    owner_token = login_user(client, owner)
    editor_token = login_user(client, editor)

    workspace = create_workspace(
        client,
        owner_token,
        cleanup_workspace,
    )
    workspace_id = workspace["id"]

    add_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/members",
        headers=auth_headers(owner_token),
        json={
            "user_id": editor["id"],
            "role": "EDITOR",
        },
    )

    assert add_response.status_code == 201

    response = client.post(
        f"/api/v1/workspaces/{workspace_id}/members",
        headers=auth_headers(editor_token),
        json={
            "user_id": another_user["id"],
            "role": "VIEWER",
        },
    )

    assert response.status_code == 403


def test_non_member_cannot_access_workspace(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    outsider = register_user(client, cleanup_user)

    owner_token = login_user(client, owner)
    outsider_token = login_user(client, outsider)

    workspace = create_workspace(
        client,
        owner_token,
        cleanup_workspace,
    )

    response = client.get(
        f"/api/v1/workspaces/{workspace['id']}",
        headers=auth_headers(outsider_token),
    )

    assert response.status_code == 404


def test_unauthenticated_user_cannot_access_workspaces(
    client: TestClient,
) -> None:
    response = client.get("/api/v1/workspaces")

    assert response.status_code in (401, 403)


def test_owner_cannot_be_added_as_workspace_member(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    owner_token = login_user(client, owner)

    workspace = create_workspace(
        client,
        owner_token,
        cleanup_workspace,
    )

    response = client.post(
        f"/api/v1/workspaces/{workspace['id']}/members",
        headers=auth_headers(owner_token),
        json={
            "user_id": owner["id"],
            "role": "VIEWER",
        },
    )

    assert response.status_code == 400


def test_owner_cannot_be_removed_from_workspace(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    owner_token = login_user(client, owner)

    workspace = create_workspace(
        client,
        owner_token,
        cleanup_workspace,
    )

    response = client.delete(
        f"/api/v1/workspaces/{workspace['id']}/members/{owner['id']}",
        headers=auth_headers(owner_token),
    )

    assert response.status_code == 400


def test_update_workspace_with_null_name_returns_422(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    token = login_user(client, owner)

    workspace = create_workspace(client, token, cleanup_workspace)

    response = client.patch(
        f"/api/v1/workspaces/{workspace['id']}",
        headers=auth_headers(token),
        json={"name": None},
    )

    assert response.status_code == 422


def test_update_workspace_without_name_keeps_existing_name(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    token = login_user(client, owner)

    workspace = create_workspace(client, token, cleanup_workspace)

    response = client.patch(
        f"/api/v1/workspaces/{workspace['id']}",
        headers=auth_headers(token),
        json={},
    )

    assert response.status_code == 200
    assert response.json()["name"] == "Test Workspace"


def test_remove_nonexistent_member_returns_404(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    token = login_user(client, owner)

    workspace = create_workspace(client, token, cleanup_workspace)

    response = client.delete(
        f"/api/v1/workspaces/{workspace['id']}/members/999999",
        headers=auth_headers(token),
    )

    assert response.status_code == 404


def test_cannot_add_duplicate_workspace_member(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    member = register_user(client, cleanup_user)

    owner_token = login_user(client, owner)

    workspace = create_workspace(client, owner_token, cleanup_workspace)
    workspace_id = workspace["id"]

    payload = {
        "user_id": member["id"],
        "role": "EDITOR",
    }

    first_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/members",
        headers=auth_headers(owner_token),
        json=payload,
    )

    assert first_response.status_code == 201

    second_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/members",
        headers=auth_headers(owner_token),
        json=payload,
    )

    assert second_response.status_code == 409


def test_removing_member_unassigns_tasks_only_in_target_workspace(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    """Removing a member unassigns their tasks only in the target workspace."""

    owner = register_user(client, cleanup_user)
    member = register_user(client, cleanup_user)

    owner_token = login_user(client, owner)
    member_id = member["id"]

    # Arrange: create two workspaces owned by the same user.
    first_workspace = create_workspace(
        client,
        owner_token,
        cleanup_workspace,
    )
    second_workspace = create_workspace(
        client,
        owner_token,
        cleanup_workspace,
    )

    first_workspace_id = cast(int, first_workspace["id"])
    second_workspace_id = cast(int, second_workspace["id"])

    # Add the same member to both workspaces.
    for workspace_id in (first_workspace_id, second_workspace_id):
        response = client.post(
            f"/api/v1/workspaces/{workspace_id}/members",
            headers=auth_headers(owner_token),
            json={
                "user_id": member_id,
                "role": "EDITOR",
            },
        )
        assert response.status_code == 201

    # Arrange: create one project in each workspace.
    first_project = client.post(
        f"/api/v1/workspaces/{first_workspace_id}/projects",
        headers=auth_headers(owner_token),
        json={"name": "First Workspace Project"},
    )
    assert first_project.status_code == 201

    second_project = client.post(
        f"/api/v1/workspaces/{second_workspace_id}/projects",
        headers=auth_headers(owner_token),
        json={"name": "Second Workspace Project"},
    )
    assert second_project.status_code == 201

    first_project_id = first_project.json()["id"]
    second_project_id = second_project.json()["id"]

    # Arrange: create and assign one task in each workspace.
    first_task = client.post(
        f"/api/v1/projects/{first_project_id}/tasks",
        headers=auth_headers(owner_token),
        json={
            "title": "Task in first workspace",
            "assignee_id": member_id,
        },
    )
    assert first_task.status_code == 201

    second_task = client.post(
        f"/api/v1/projects/{second_project_id}/tasks",
        headers=auth_headers(owner_token),
        json={
            "title": "Task in second workspace",
            "assignee_id": member_id,
        },
    )
    assert second_task.status_code == 201

    first_task_id = first_task.json()["id"]
    second_task_id = second_task.json()["id"]

    assert first_task.json()["assignee_id"] == member_id
    assert second_task.json()["assignee_id"] == member_id

    # Act: remove the member from the first workspace.
    remove_response = client.delete(
        f"/api/v1/workspaces/{first_workspace_id}/members/{member_id}",
        headers=auth_headers(owner_token),
    )
    assert remove_response.status_code == 204

    # Assert: the first task is preserved but unassigned.
    first_task_after = client.get(
        f"/api/v1/projects/{first_project_id}/tasks",
        headers=auth_headers(owner_token),
    )
    assert first_task_after.status_code == 200

    first_tasks = first_task_after.json()["items"]
    updated_first_task = next(
        task for task in first_tasks if task["id"] == first_task_id
    )

    assert updated_first_task["assignee_id"] is None
    assert updated_first_task["title"] == "Task in first workspace"

    # Assert: the task in the second workspace remains assigned.
    second_task_after = client.get(
        f"/api/v1/projects/{second_project_id}/tasks",
        headers=auth_headers(owner_token),
    )
    assert second_task_after.status_code == 200

    second_tasks = second_task_after.json()["items"]
    unchanged_second_task = next(
        task for task in second_tasks if task["id"] == second_task_id
    )

    assert unchanged_second_task["assignee_id"] == member_id


def test_owner_can_change_member_role_between_editor_and_viewer(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    member = register_user(client, cleanup_user)

    owner_token = login_user(client, owner)
    workspace = create_workspace(client, owner_token, cleanup_workspace)
    workspace_id = workspace["id"]

    add_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/members",
        headers=auth_headers(owner_token),
        json={"user_id": member["id"], "role": "VIEWER"},
    )
    assert add_response.status_code == 201

    promote_response = client.patch(
        f"/api/v1/workspaces/{workspace_id}/members/{member['id']}",
        headers=auth_headers(owner_token),
        json={"role": "EDITOR"},
    )
    assert promote_response.status_code == 200
    assert promote_response.json() == {
        "user_id": member["id"],
        "role": "EDITOR",
    }

    demote_response = client.patch(
        f"/api/v1/workspaces/{workspace_id}/members/{member['id']}",
        headers=auth_headers(owner_token),
        json={"role": "VIEWER"},
    )
    assert demote_response.status_code == 200
    assert demote_response.json() == {
        "user_id": member["id"],
        "role": "VIEWER",
    }


def test_admin_can_change_member_role(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
    promote_to_admin: object,
) -> None:
    from collections.abc import Callable

    promote_admin = cast(Callable[[int], None], promote_to_admin)

    owner = register_user(client, cleanup_user)
    member = register_user(client, cleanup_user)
    admin = register_user(client, cleanup_user)
    promote_admin(admin["id"])

    owner_token = login_user(client, owner)
    admin_token = login_user(client, admin)

    workspace = create_workspace(client, owner_token, cleanup_workspace)
    workspace_id = workspace["id"]

    add_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/members",
        headers=auth_headers(owner_token),
        json={"user_id": member["id"], "role": "VIEWER"},
    )
    assert add_response.status_code == 201

    response = client.patch(
        f"/api/v1/workspaces/{workspace_id}/members/{member['id']}",
        headers=auth_headers(admin_token),
        json={"role": "EDITOR"},
    )
    assert response.status_code == 200
    assert response.json() == {"user_id": member["id"], "role": "EDITOR"}


def test_change_member_role_validation_and_permissions(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
    promote_to_admin: object,
) -> None:
    from collections.abc import Callable

    promote_admin = cast(Callable[[int], None], promote_to_admin)

    owner = register_user(client, cleanup_user)
    editor = register_user(client, cleanup_user)
    viewer = register_user(client, cleanup_user)
    outsider = register_user(client, cleanup_user)
    admin_member = register_user(client, cleanup_user)
    promote_admin(admin_member["id"])

    owner_token = login_user(client, owner)
    editor_token = login_user(client, editor)
    viewer_token = login_user(client, viewer)
    outsider_token = login_user(client, outsider)
    admin_member_token = login_user(client, admin_member)

    workspace = create_workspace(client, owner_token, cleanup_workspace)
    workspace_id = workspace["id"]

    for user_id, role in (
        (editor["id"], "EDITOR"),
        (viewer["id"], "VIEWER"),
        (admin_member["id"], "EDITOR"),
    ):
        add_response = client.post(
            f"/api/v1/workspaces/{workspace_id}/members",
            headers=auth_headers(owner_token),
            json={"user_id": user_id, "role": role},
        )
        assert add_response.status_code == 201

    # Non-owners cannot change member roles.
    assert (
        client.patch(
            f"/api/v1/workspaces/{workspace_id}/members/{viewer['id']}",
            headers=auth_headers(editor_token),
            json={"role": "EDITOR"},
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/v1/workspaces/{workspace_id}/members/{editor['id']}",
            headers=auth_headers(viewer_token),
            json={"role": "VIEWER"},
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/v1/workspaces/{workspace_id}/members/{editor['id']}",
            headers=auth_headers(outsider_token),
            json={"role": "VIEWER"},
        ).status_code
        == 404
    )

    # Cannot assign OWNER role.
    invalid_role = client.patch(
        f"/api/v1/workspaces/{workspace_id}/members/{editor['id']}",
        headers=auth_headers(owner_token),
        json={"role": "OWNER"},
    )
    assert invalid_role.status_code == 422

    # Cannot change the workspace owner's role.
    assert (
        client.patch(
            f"/api/v1/workspaces/{workspace_id}/members/{owner['id']}",
            headers=auth_headers(owner_token),
            json={"role": "EDITOR"},
        ).status_code
        == 400
    )

    # Cannot change your own workspace role (e.g., admin who is also a member).
    assert (
        client.patch(
            f"/api/v1/workspaces/{workspace_id}/members/{admin_member['id']}",
            headers=auth_headers(admin_member_token),
            json={"role": "VIEWER"},
        ).status_code
        == 400
    )

    # Non-existent member returns 404.
    missing_member = client.patch(
        f"/api/v1/workspaces/{workspace_id}/members/999999",
        headers=auth_headers(owner_token),
        json={"role": "EDITOR"},
    )
    assert missing_member.status_code == 404
    assert WORKSPACE_MEMBER_NOT_FOUND in missing_member.text


def test_demoting_editor_to_viewer_preserves_existing_task_assignee_but_blocks_new(
    client: TestClient,
    cleanup_user: list[int],
    cleanup_workspace: list[int],
) -> None:
    owner = register_user(client, cleanup_user)
    member = register_user(client, cleanup_user)

    owner_token = login_user(client, owner)
    workspace = create_workspace(client, owner_token, cleanup_workspace)
    workspace_id = workspace["id"]

    add_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/members",
        headers=auth_headers(owner_token),
        json={"user_id": member["id"], "role": "EDITOR"},
    )
    assert add_response.status_code == 201

    project_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/projects",
        headers=auth_headers(owner_token),
        json={"name": "Role Demotion Project"},
    )
    assert project_response.status_code == 201
    project_id = project_response.json()["id"]

    assigned_task = client.post(
        f"/api/v1/projects/{project_id}/tasks",
        headers=auth_headers(owner_token),
        json={"title": "Existing assigned task", "assignee_id": member["id"]},
    )
    assert assigned_task.status_code == 201
    assert assigned_task.json()["assignee_id"] == member["id"]

    # Demote EDITOR to VIEWER.
    demote_response = client.patch(
        f"/api/v1/workspaces/{workspace_id}/members/{member['id']}",
        headers=auth_headers(owner_token),
        json={"role": "VIEWER"},
    )
    assert demote_response.status_code == 200
    assert demote_response.json()["role"] == "VIEWER"

    # Existing task keeps its assignee_id.
    tasks_after = client.get(
        f"/api/v1/projects/{project_id}/tasks",
        headers=auth_headers(owner_token),
    )
    assert tasks_after.status_code == 200
    assert tasks_after.json()["items"][0]["assignee_id"] == member["id"]

    # VIEWER cannot be assigned to a new task.
    new_task = client.post(
        f"/api/v1/projects/{project_id}/tasks",
        headers=auth_headers(owner_token),
        json={"title": "Blocked new assignment", "assignee_id": member["id"]},
    )
    assert new_task.status_code == 400
