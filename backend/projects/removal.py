"""The work of somebody who is taken off a project (``remove_annotator``, ``remove_reviewer``,
``remove_superchecker``, and through them deactivation and removal from a workspace).

Only their own row that was never given and that nothing is built on is deleted. Everything submitted, reviewed or
sent back stays. A task that would then wait for the person who is gone is opened to a pull again, and whoever pulls
it takes their row over.
"""

from tasks.models import (
    ANNOTATED,
    ANNOTATOR_ANNOTATION,
    DRAFT,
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
        setattr(task, field, None)
        task.save(update_fields=[field])


def release_annotator(task, user):
    """Take the annotator ``user`` off the unfinished task ``task``."""
    own = Annotation.objects.filter(
        task=task, completed_by=user, annotation_type=ANNOTATOR_ANNOTATION
    ).first()
    review = own and Annotation.objects.filter(parent_annotation=own).first()
    if review is not None:
        # sent back to them: it goes to the review again as they last saved it, as a resubmission would send it
        own.annotation_status = LABELED
        own.save(update_fields=["annotation_status", "updated_at"])
        if review.annotation_status == TO_BE_REVISED:
            review.annotation_status = UNREVIEWED
            review.save(update_fields=["annotation_status", "updated_at"])
        submitted = task.annotations.filter(
            annotation_type=ANNOTATOR_ANNOTATION, annotation_status=LABELED
        ).count()
        if submitted >= task.project_id.required_annotators_per_task:
            task.task_status = ANNOTATED
            task.save(update_fields=["task_status"])
            release_the_gone(task.pk)
        return
    if own is not None:
        if own.annotation_status not in UNFINISHED_ANNOTATION:
            return  # submitted, waiting for the co-annotators: it stays theirs
        own.delete()
    task.annotation_users.remove(user)
    if not task.annotations.exclude(annotation_type=ANNOTATOR_ANNOTATION).exists():
        task.review_user = None
        task.super_check_user = None
        task.revision_loop_count = default_revision_loop_count_value()
        task.save(
            update_fields=["review_user", "super_check_user", "revision_loop_count"]
        )


def _delete_unless_given(task, user, annotation_type):
    """Delete ``user``'s review or super check row of ``task`` if it was never given and nothing is built on it.
    False when the row has to stay."""
    own = Annotation.objects.filter(
        task=task, completed_by=user, annotation_type=annotation_type
    ).first()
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
