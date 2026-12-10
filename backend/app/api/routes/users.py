"""FR-15: Users CRUD endpoints.

Implements the authoritative user list that FR-9 (LLM owner resolution)
and FR-16 (per-assignee email routing) depend on.

Endpoints
---------
- GET    /api/users             → list (paginated)
- POST   /api/users             → create (201 / 409 on email conflict)
- GET    /api/users/{id}        → 200 / 404
- PATCH  /api/users/{id}        → 200 / 404 / 409
- DELETE /api/users/{id}        → 204 / 404
"""

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models import User
from app.schemas.user import UserCreate, UserListResponse, UserRead, UserUpdate

logger = logging.getLogger("ama.routes.users")

router = APIRouter(prefix="/api/users", tags=["users"])


def _conflict(message: str, details: dict[str, str] | None = None) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": "USER_EMAIL_CONFLICT",
            "message": message,
            "details": details or {},
        },
    )


async def _get_user_or_404(user_id: str, session: AsyncSession) -> User:
    user = (
        await session.execute(select(User).where(User.id == user_id))
    ).scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "USER_NOT_FOUND",
                "message": f"User {user_id} not found",
                "details": {},
            },
        )
    return user


@router.get("", response_model=UserListResponse)
async def list_users(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db),
) -> UserListResponse:
    """List users paginated. Useful for the frontend user-management page."""
    count_stmt = select(func.count(User.id))
    total = (await session.execute(count_stmt)).scalar_one()
    rows = (
        await session.execute(
            select(User).order_by(User.created_at.desc()).limit(limit).offset(offset)
        )
    ).scalars().all()
    return UserListResponse(
        items=[UserRead.model_validate(u) for u in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("", response_model=UserRead, status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: UserCreate,
    session: AsyncSession = Depends(get_db),
) -> UserRead:
    """Create a user. Returns 409 if the email is already taken."""
    name = payload.name.strip()
    email = payload.email.strip().lower()
    if not name or not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "INVALID_USER_PAYLOAD",
                "message": "name and email are required",
                "details": {},
            },
        )
    # Pre-check for nicer error message; we still rely on the unique
    # constraint as the source of truth.
    existing = (
        await session.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()
    if existing is not None:
        raise _conflict(
            f"User with email {email!r} already exists",
            details={"email": email},
        )
    user = User(
        id=str(uuid.uuid4()),
        name=name,
        email=email,
        role=payload.role,
    )
    session.add(user)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise _conflict(
            f"User with email {email!r} already exists",
            details={"email": email},
        ) from None
    await session.refresh(user)
    return UserRead.model_validate(user)


@router.get("/{user_id}", response_model=UserRead)
async def get_user(
    user_id: str,
    session: AsyncSession = Depends(get_db),
) -> UserRead:
    """Fetch one user by id. Returns 404 if the user doesn't exist."""
    user = await _get_user_or_404(user_id, session)
    return UserRead.model_validate(user)


@router.patch("/{user_id}", response_model=UserRead)
async def update_user(
    user_id: str,
    payload: UserUpdate,
    session: AsyncSession = Depends(get_db),
) -> UserRead:
    """Partial update of a user. Returns 409 if the new email collides."""
    user = await _get_user_or_404(user_id, session)

    update_data = payload.model_dump(exclude_unset=True)
    if not update_data:
        return UserRead.model_validate(user)

    if "email" in update_data and update_data["email"] is not None:
        new_email = update_data["email"].strip().lower()
        if not new_email:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "INVALID_USER_PAYLOAD",
                    "message": "email cannot be empty",
                    "details": {},
                },
            )
        # Pre-check for collisions.
        collision = (
            await session.execute(
                select(User).where(User.email == new_email, User.id != user_id)
            )
        ).scalar_one_or_none()
        if collision is not None:
            raise _conflict(
                f"User with email {new_email!r} already exists",
                details={"email": new_email},
            )
        user.email = new_email

    if "name" in update_data and update_data["name"] is not None:
        new_name = update_data["name"].strip()
        if not new_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "INVALID_USER_PAYLOAD",
                    "message": "name cannot be empty",
                    "details": {},
                },
            )
        user.name = new_name

    if "role" in update_data and update_data["role"] is not None:
        user.role = update_data["role"]

    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise _conflict(
            f"User with email {update_data.get('email', user.email)!r} already exists",
            details={"email": update_data.get("email", user.email)},
        ) from None
    await session.refresh(user)
    return UserRead.model_validate(user)


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: str,
    session: AsyncSession = Depends(get_db),
) -> None:
    """Delete a user. Returns 204 on success, 404 if the user doesn't exist."""
    user = await _get_user_or_404(user_id, session)
    await session.delete(user)
    await session.commit()
    return None
