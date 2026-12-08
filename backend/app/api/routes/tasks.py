import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.database import get_db
from app.models.enums import TaskStatus
from app.models.task import Task
from app.models.user import User
from app.schemas.email import TaskItem, TaskUpdate

router = APIRouter(prefix="/tasks", tags=["tasks"])


@router.patch("/{task_id}", response_model=TaskItem)
def update_task_status(
    task_id: uuid.UUID,
    body: TaskUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Task:
    """The user's decision on a task: approve, dismiss, start or complete it.

    AI never calls this; a task only leaves SUGGESTED because the user said so.
    """
    task = db.query(Task).filter(Task.id == task_id, Task.user_id == current_user.id).first()
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")

    task.status = body.status
    if body.status is not TaskStatus.SUGGESTED:
        task.is_user_confirmed = True
    task.completed_at = datetime.now(timezone.utc) if body.status is TaskStatus.COMPLETED else None
    db.commit()
    db.refresh(task)
    return task
