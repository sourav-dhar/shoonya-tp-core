"""The work of somebody who is taken off a project (``remove_annotator``, ``remove_reviewer``,
``remove_superchecker``, and through them deactivation and removal from a workspace). Removal freezes a person in the
whole project, so each of them releases all three roles (``release_all``).

Only their own row that was never given and that nothing is built on is deleted. Everything submitted, reviewed or
sent back stays. A task that would then wait for the person who is gone is opened to a pull again, and whoever pulls
it takes their row over. Call these inside a transaction: the rows they decide on are locked.
"""

from projects.label_config_source import is_custom_project_type
from projects.models import REVIEW_STAGE, SUPERCHECK_STAGE
from tasks.models import (
    ANNOTATED,
    ANNOTATOR_ANNOTATION,
    DRAFT,
    INCOMPLETE,
    LABELED,
    REVIEWED,
    REVIEWER_ANNOTATION,
    SKIPPED,
    SUPER_CHECKER_ANNOTATION,
    TO_BE_REVISED,
    UNLABELED,
    UNREVIEWED,
    UNVALIDATED,
    Annotation,
    Task,
    default_revision_loop_count_value,
)

#: an annotator's row that was not submitted
UNFINISHED_ANNOTATION = (UNLABELED, DRAFT, SKIPPED)
#: a review or super check row that may not have been given (``unreviewed`` / ``unvalidated``: as the pull makes it)
UNFINISHED_CHECK = (UNLABELED, UNREVIEWED, UNVALIDATED, DRAFT, SKIPPED)


def is_gone(project, user):
    """Whether ``user`` no longer works on ``project``: removed (frozen) from it, or deactivated."""
    return user is not None and (
        not user.is_active or project.frozen_users.filter(pk=user.pk).exists()
    )


def release_the_gone(task_id):
    """A task that waits for a reviewer or super checker who is gone is opened to a pull again (their row stays)."""
    task = Task.objects.get(pk=task_id)
    field = {ANNOTATED: "review_user", REVIEWED: "super_check_user"}.get(
        task.task_status
    )
    if field and is_gone(task.project_id, getattr(task, field)):
        # conditional, without a lock: the submit route calls this outside a transaction
        Task.objects.filter(pk=task.pk, **{field: getattr(task, field)}).update(
            **{field: None}
        )


def release_all(project, user):
    """Release every task of ``project`` that waits for ``user`` as annotator, reviewer or super checker."""
    for waits_on, status, release in (
        ("annotation_users", INCOMPLETE, release_annotator),
        ("review_user", ANNOTATED, release_reviewer),
        ("super_check_user", REVIEWED, release_superchecker),
    ):
        tasks = Task.objects.filter(
            project_id=project.pk, task_status=status, **{waits_on: user}
        ).order_by("pk")
        # as in the pulls: a custom project's task rows are not locked, a schema publish rewrites them all at once
        if not is_custom_project_type(project.project_type):
            tasks = tasks.select_for_update()
        for task in tasks:
            release(task, user)


def _own_row(task, user, annotation_type):
    """``user``'s row of ``task``, locked: a save of it that is under way is waited for, not lost."""
    return (
        Annotation.objects.select_for_update()
        .filter(task=task, completed_by=user, annotation_type=annotation_type)
        .first()
    )


def _holds_nothing(own, sent_back):
    """Whether an annotator's row that had been submitted or sent back has nothing to hand on: no answers, or a return
    that was skipped."""
    return own.annotation_status != LABELED and (
        not own.result or (sent_back and own.annotation_status == SKIPPED)
    )


def release_annotator(task, user):
    """Take the annotator ``user`` off the unfinished task ``task``."""
    own = _own_row(task, user, ANNOTATOR_ANNOTATION)
    review = own and Annotation.objects.filter(parent_annotation=own).first()
    # ``annotated_at`` is set by the first submission: a row turned back into a draft or skipped since is still one
    submitted = own is not None and (
        review is not None
        or own.annotated_at is not None
        or own.annotation_status not in UNFINISHED_ANNOTATION
    )
    if submitted and not _holds_nothing(own, review is not None):
        _count_as_submitted(task, own, review)
        return
    if own is not None and not submitted:
        own.delete()
    # a row that stays (it holds nothing) is taken over by the next annotator to pull the task
    task.annotation_users.remove(user)
    if not task.annotations.exclude(annotation_type=ANNOTATOR_ANNOTATION).exists():
        task.review_user = None
        task.super_check_user = None
        task.revision_loop_count = default_revision_loop_count_value()
        task.save(
            update_fields=["review_user", "super_check_user", "revision_loop_count"]
        )


def _count_as_submitted(task, own, review):
    """``own`` keeps its author and counts again as their submission, as if they had sent it (again)."""
    if own.annotation_status != LABELED:
        own.annotation_status = LABELED
        own.save(update_fields=["annotation_status", "updated_at"])
    if review is not None and review.annotation_status == TO_BE_REVISED:
        review.annotation_status = UNREVIEWED
        review.save(update_fields=["annotation_status", "updated_at"])
    project = task.project_id
    submitted = task.annotations.filter(
        annotation_type=ANNOTATOR_ANNOTATION, annotation_status=LABELED
    ).count()
    if submitted < project.required_annotators_per_task:
        return
    task.task_status = ANNOTATED
    if (
        project.project_stage not in (REVIEW_STAGE, SUPERCHECK_STAGE)
        and submitted == 1
    ):
        task.correct_annotation = own
    task.save(update_fields=["task_status", "correct_annotation"])
    release_the_gone(task.pk)


def _delete_unless_given(task, user, annotation_type):
    """Delete ``user``'s review or super check row of ``task`` if it was never given and nothing is built on it.
    False when the row has to stay."""
    own = _own_row(task, user, annotation_type)
    if own is None:
        return True
    # ``annotated_at`` is set when a row is first accepted, sent back, validated or rejected
    if (
        own.annotation_status not in UNFINISHED_CHECK
        or own.annotated_at is not None
        or Annotation.objects.filter(parent_annotation=own).exists()
    ):
        return False
    own.delete()
    return True


def release_reviewer(task, user):
    """Take the reviewer ``user`` off the task ``task``, which waits for their review."""
    if _delete_unless_given(task, user, REVIEWER_ANNOTATION):
        task.super_check_user = None
        task.revision_loop_count = default_revision_loop_count_value()
    task.review_user = None
    task.save(update_fields=["review_user", "super_check_user", "revision_loop_count"])


def release_superchecker(task, user):
    """Take the super checker ``user`` off the task ``task``, which waits for their check."""
    if _delete_unless_given(task, user, SUPER_CHECKER_ANNOTATION):
        task.revision_loop_count["super_check_count"] = 0
    task.super_check_user = None
    task.save(update_fields=["super_check_user", "revision_loop_count"])
