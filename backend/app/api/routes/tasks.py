import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.database import get_db
from app.models.email import Email
from app.models.enums import TaskStatus
from app.models.task import Task
from app.models.user import User
from app.schemas.email import TaskItem, TaskListItem, TaskSummary, TaskUpdate

router = APIRouter(prefix="/tasks", tags=["tasks"])


_STATE_ORDER = {"pending": 0, "completed": 1, "dismissed": 2}


@router.get("/summary", response_model=TaskSummary)
def task_summary(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TaskSummary:
    """Counts for the sidebar badge: pending tasks, and how many are unseen.

    Excludes tasks whose source email is spam, the same as list_tasks, so the
    badge never disagrees with what the Tasks view actually shows.
    """
    pending_filter = (Task.user_id == current_user.id) & Task.status.in_(
        (TaskStatus.SUGGESTED, TaskStatus.APPROVED, TaskStatus.IN_PROGRESS)
    )
    base = db.query(Task).join(Email, Task.source_email_id == Email.id).filter(Email.is_spam.is_(False))
    pending = base.filter(pending_filter).count()
    unread = base.filter(pending_filter, Task.is_unread.is_(True)).count()
    return TaskSummary(unread=unread, pending=pending)


@router.get("", response_model=list[TaskListItem])
def list_tasks(
    include_dismissed: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[TaskListItem]:
    """Every task across the inbox: unseen pending tasks first, then other
    pending work (soonest due date first), then completed.

    A task whose source email is spam is excluded: spam hides the email
    from the inbox, and the task it produced should not linger behind in
    the Tasks view either. source_email_id is a required column (every
    task has exactly one source email), so this is a plain inner join --
    it never drops a task that would otherwise be shown.
    """
    tasks = (
        db.query(Task)
        .join(Email, Task.source_email_id == Email.id)
        .filter(Task.user_id == current_user.id, Email.is_spam.is_(False))
        .all()
    )
    if not include_dismissed:
        tasks = [t for t in tasks if t.status is not TaskStatus.DISMISSED]
    tasks.sort(
        key=lambda t: (
            _STATE_ORDER[t.state],
            not (t.is_unread and t.state == "pending"),
            t.due_date is None,
            t.due_date or datetime.max.date(),
            -t.created_at.timestamp(),
        )
    )
    return [
        TaskListItem(
            **TaskItem.model_validate(t).model_dump(),
            source_email_id=t.source_email_id,
            email_subject=t.source_email.subject,
            email_sender=t.source_email.sender,
            email_received_at=t.source_email.received_at,
            created_at=t.created_at,
        )
        for t in tasks
    ]


@router.patch("/{task_id}", response_model=TaskItem)
def update_task_status(
    task_id: uuid.UUID,
    body: TaskUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Task:
    """The user's decision on a task: mark it seen, done, dismissed or restored.

    Opening a task sends is_unread=false. AI never calls this; a task only
    leaves pending because the user said so (or a confirmation email arrived,
    see classification_ai._complete_matching_tasks).
    """
    task = db.query(Task).filter(Task.id == task_id, Task.user_id == current_user.id).first()
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")

    if body.is_unread is not None:
        task.is_unread = body.is_unread
    if body.status is not None:
        task.status = body.status
        if body.status is not TaskStatus.SUGGESTED:
            task.is_user_confirmed = True
        if body.status is TaskStatus.COMPLETED:
            task.is_unread = False
        task.completed_at = datetime.now(timezone.utc) if body.status is TaskStatus.COMPLETED else None
    db.commit()
    db.refresh(task)
    return task
