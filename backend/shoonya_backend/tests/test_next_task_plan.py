"""``POST /projects/<id>/next/`` and the review and super check pulls must not depend on the statistics of Postgres,
and the rewrite of their queries must not change who gets which task.

The same planner cliff as in ``test_task_list_plan`` (read its docstring for how the statistics get that way):

* the next-task endpoint built ``Task.objects.filter(annotations__in=ann).distinct()`` and then
  ``ann.filter(task__in=<that>)``: with 300 tasks the second query ran for more than 20 s;
* ``assign_new_review_tasks`` and ``assign_new_supercheck_tasks`` put the ``DISTINCT`` queryset of the eligible tasks
  inside ``IN``: with the statistics of the assignment table missing too, 1000 tasks took 5 to 12 s and 2000 tasks
  from 19 s to more than 30 s."""
import json
import os
from datetime import datetime, timedelta, timezone

from django.db import connection, transaction

from projects.models import Project
from projects.views import annotations_of_task_ids
from tasks.models import Annotation, Task
from users.models import User

from .helpers import TenantTestCase
from .test_task_list_plan import stale_statistics

# what both endpoints answered BEFORE the rewrite, recorded on the code of master (RECORD_GOLDEN=1, see below)
GOLDEN_NEXT = {
    "annotator/ann-None-validated": "204",
    "annotator/ann-annotation-draft": "s8,204",
    "annotator/ann-annotation-labeled": "s5,s6,s7,s11,s12,s13,204",
    "annotator/ann-annotation-nonsense": "204",
    "annotator/ann-annotation-skipped": "s10,204",
    "annotator/ann-annotation-to_be_revised": "s9,204",
    "annotator/ann-annotation-unlabeled": "org A text,s0,s1,s2,s3,s4,204",
    "annotator/ann-review-accepted": "204",
    "annotator/ann-review-unreviewed": "204",
    "annotator/ann-supercheck-unvalidated": "204",
    "annotator/ann-supercheck-validated": "204",
    "annotator/search-extra-first-has-it": "s6,204",
    "annotator/search-extra-first-lacks-it": "org A text,s0,s1,s2,s3,s4,204",
    "annotator/search-id": "s6,204",
    "annotator/search-id-not-in-list": "204",
    "annotator/search-nothing": "204",
    "annotator/search-review": "204",
    "annotator/search-text": "s11,s12,s13,204",
    "annotator/search-text-unlabeled": "org A text,204",
    "annotator/search-unknown-key": "s5,s6,s7,s11,s12,s13,204",
    "annotator/task-annotation-annotated": "s1,s3,204",
    "annotator/task-annotation-incomplete": "org A text,s0,s2,204",
    "annotator/task-annotation-reviewed": "204",
    "annotator/task-review-annotated": "204",
    "annotator/task-review-incomplete": "204",
    "annotator/task-review-reviewed": "204",
    "annotator/task-supercheck-annotated": "204",
    "annotator/task-supercheck-incomplete": "204",
    "annotator/task-supercheck-reviewed": "204",
    "annotator/unassigned-annotation": "org A text,s0,s2,204",
    "annotator/unassigned-review": "204",
    "annotator/unassigned-supercheck": "204",
    "checker/ann-None-validated": "s6,204",
    "checker/ann-annotation-draft": "204",
    "checker/ann-annotation-labeled": "204",
    "checker/ann-annotation-nonsense": "204",
    "checker/ann-annotation-skipped": "204",
    "checker/ann-annotation-to_be_revised": "204",
    "checker/ann-annotation-unlabeled": "204",
    "checker/ann-review-accepted": "s12,204",
    "checker/ann-review-unreviewed": "204",
    "checker/ann-supercheck-unvalidated": "s5,204",
    "checker/ann-supercheck-validated": "s6,204",
    "checker/search-extra-first-has-it": "204",
    "checker/search-extra-first-lacks-it": "204",
    "checker/search-id": "204",
    "checker/search-id-not-in-list": "204",
    "checker/search-nothing": "204",
    "checker/search-review": "204",
    "checker/search-text": "204",
    "checker/search-text-unlabeled": "204",
    "checker/search-unknown-key": "204",
    "checker/task-annotation-annotated": "204",
    "checker/task-annotation-incomplete": "204",
    "checker/task-annotation-reviewed": "204",
    "checker/task-review-annotated": "204",
    "checker/task-review-incomplete": "204",
    "checker/task-review-reviewed": "204",
    "checker/task-supercheck-annotated": "204",
    "checker/task-supercheck-incomplete": "org A text,204",
    "checker/task-supercheck-reviewed": "s8,204",
    "checker/unassigned-annotation": "204",
    "checker/unassigned-review": "204",
    "checker/unassigned-supercheck": "s8,204",
    "chk2/ann-None-validated": "s7,204",
    "chk2/ann-annotation-draft": "204",
    "chk2/ann-annotation-labeled": "204",
    "chk2/ann-annotation-nonsense": "204",
    "chk2/ann-annotation-skipped": "204",
    "chk2/ann-annotation-to_be_revised": "204",
    "chk2/ann-annotation-unlabeled": "204",
    "chk2/ann-review-accepted": "204",
    "chk2/ann-review-unreviewed": "204",
    "chk2/ann-supercheck-unvalidated": "s11,204",
    "chk2/ann-supercheck-validated": "s7,204",
    "chk2/search-extra-first-has-it": "204",
    "chk2/search-extra-first-lacks-it": "204",
    "chk2/search-id": "204",
    "chk2/search-id-not-in-list": "204",
    "chk2/search-nothing": "204",
    "chk2/search-review": "204",
    "chk2/search-text": "204",
    "chk2/search-text-unlabeled": "204",
    "chk2/search-unknown-key": "204",
    "chk2/task-annotation-annotated": "204",
    "chk2/task-annotation-incomplete": "204",
    "chk2/task-annotation-reviewed": "204",
    "chk2/task-review-annotated": "204",
    "chk2/task-review-incomplete": "204",
    "chk2/task-review-reviewed": "204",
    "chk2/task-supercheck-annotated": "204",
    "chk2/task-supercheck-incomplete": "204",
    "chk2/task-supercheck-reviewed": "204",
    "chk2/unassigned-annotation": "204",
    "chk2/unassigned-review": "204",
    "chk2/unassigned-supercheck": "204",
    "manager/ann-None-validated": "s6,s7,204",
    "manager/ann-annotation-draft": "s8,204",
    "manager/ann-annotation-labeled": "s5,s6,s7,s9,s11,s12,s13,204",
    "manager/ann-annotation-nonsense": "204",
    "manager/ann-annotation-skipped": "s10,204",
    "manager/ann-annotation-to_be_revised": "s9,204",
    "manager/ann-annotation-unlabeled": "org A text,s0,s1,s2,s3,s4,204",
    "manager/ann-review-accepted": "s6,s7,s11,s12,204",
    "manager/ann-review-unreviewed": "s5,204",
    "manager/ann-supercheck-unvalidated": "s5,s11,204",
    "manager/ann-supercheck-validated": "s6,s7,204",
    "manager/search-extra-first-has-it": "s6,204",
    "manager/search-extra-first-lacks-it": "org A text,s0,s1,s2,s3,s4,204",
    "manager/search-id": "s6,204",
    "manager/search-id-not-in-list": "204",
    "manager/search-nothing": "204",
    "manager/search-review": "s6,204",
    "manager/search-text": "s11,s12,s13,204",
    "manager/search-text-unlabeled": "org A text,204",
    "manager/search-unknown-key": "s5,s6,s7,s9,s11,s12,s13,204",
    "manager/stage1-review": "403",
    "manager/stage1-supercheck": "403",
    "manager/stage2-review": "s6,s7,s11,s12,204",
    "manager/stage2-supercheck": "403",
    "manager/task-annotation-annotated": "s1,s3,204",
    "manager/task-annotation-incomplete": "org A text,s0,s2,s4,s6,s7,s9,s10,s11,s12,s13,204",
    "manager/task-annotation-reviewed": "s5,s8,204",
    "manager/task-review-annotated": "s1,s3,204",
    "manager/task-review-incomplete": "org A text,s0,s2,s4,s6,s7,s9,s10,s11,s12,s13,204",
    "manager/task-review-reviewed": "s5,s8,204",
    "manager/task-supercheck-annotated": "s1,s3,204",
    "manager/task-supercheck-incomplete": "org A text,s0,s2,s4,s6,s7,s9,s10,s11,s12,s13,204",
    "manager/task-supercheck-reviewed": "s5,s8,204",
    "manager/unassigned-annotation": "org A text,s0,s2,s4,s6,s7,s9,s10,s11,s12,s13,204",
    "manager/unassigned-review": "s1,s3,204",
    "manager/unassigned-supercheck": "s5,s8,204",
    "other_owner/ann-None-validated": "404",
    "other_owner/ann-annotation-draft": "404",
    "other_owner/ann-annotation-labeled": "404",
    "other_owner/ann-annotation-nonsense": "404",
    "other_owner/ann-annotation-skipped": "404",
    "other_owner/ann-annotation-to_be_revised": "404",
    "other_owner/ann-annotation-unlabeled": "404",
    "other_owner/ann-review-accepted": "404",
    "other_owner/ann-review-unreviewed": "404",
    "other_owner/ann-supercheck-unvalidated": "404",
    "other_owner/ann-supercheck-validated": "404",
    "other_owner/search-extra-first-has-it": "404",
    "other_owner/search-extra-first-lacks-it": "404",
    "other_owner/search-id": "404",
    "other_owner/search-id-not-in-list": "404",
    "other_owner/search-nothing": "404",
    "other_owner/search-review": "404",
    "other_owner/search-text": "404",
    "other_owner/search-text-unlabeled": "404",
    "other_owner/search-unknown-key": "404",
    "other_owner/task-annotation-annotated": "404",
    "other_owner/task-annotation-incomplete": "404",
    "other_owner/task-annotation-reviewed": "404",
    "other_owner/task-review-annotated": "404",
    "other_owner/task-review-incomplete": "404",
    "other_owner/task-review-reviewed": "404",
    "other_owner/task-supercheck-annotated": "404",
    "other_owner/task-supercheck-incomplete": "404",
    "other_owner/task-supercheck-reviewed": "404",
    "other_owner/unassigned-annotation": "404",
    "other_owner/unassigned-review": "404",
    "other_owner/unassigned-supercheck": "404",
    "outsider/ann-None-validated": "404",
    "outsider/ann-annotation-draft": "404",
    "outsider/ann-annotation-labeled": "404",
    "outsider/ann-annotation-nonsense": "404",
    "outsider/ann-annotation-skipped": "404",
    "outsider/ann-annotation-to_be_revised": "404",
    "outsider/ann-annotation-unlabeled": "404",
    "outsider/ann-review-accepted": "404",
    "outsider/ann-review-unreviewed": "404",
    "outsider/ann-supercheck-unvalidated": "404",
    "outsider/ann-supercheck-validated": "404",
    "outsider/search-extra-first-has-it": "404",
    "outsider/search-extra-first-lacks-it": "404",
    "outsider/search-id": "404",
    "outsider/search-id-not-in-list": "404",
    "outsider/search-nothing": "404",
    "outsider/search-review": "404",
    "outsider/search-text": "404",
    "outsider/search-text-unlabeled": "404",
    "outsider/search-unknown-key": "404",
    "outsider/task-annotation-annotated": "404",
    "outsider/task-annotation-incomplete": "404",
    "outsider/task-annotation-reviewed": "404",
    "outsider/task-review-annotated": "404",
    "outsider/task-review-incomplete": "404",
    "outsider/task-review-reviewed": "404",
    "outsider/task-supercheck-annotated": "404",
    "outsider/task-supercheck-incomplete": "404",
    "outsider/task-supercheck-reviewed": "404",
    "outsider/unassigned-annotation": "404",
    "outsider/unassigned-review": "404",
    "outsider/unassigned-supercheck": "404",
    "owner/ann-None-validated": "s6,s7,204",
    "owner/ann-annotation-draft": "s8,204",
    "owner/ann-annotation-labeled": "s5,s6,s7,s9,s11,s12,s13,204",
    "owner/ann-annotation-nonsense": "204",
    "owner/ann-annotation-skipped": "s10,204",
    "owner/ann-annotation-to_be_revised": "s9,204",
    "owner/ann-annotation-unlabeled": "org A text,s0,s1,s2,s3,s4,204",
    "owner/ann-review-accepted": "s6,s7,s11,s12,204",
    "owner/ann-review-unreviewed": "s5,204",
    "owner/ann-supercheck-unvalidated": "s5,s11,204",
    "owner/ann-supercheck-validated": "s6,s7,204",
    "owner/search-extra-first-has-it": "s6,204",
    "owner/search-extra-first-lacks-it": "org A text,s0,s1,s2,s3,s4,204",
    "owner/search-id": "s6,204",
    "owner/search-id-not-in-list": "204",
    "owner/search-nothing": "204",
    "owner/search-review": "s6,204",
    "owner/search-text": "s11,s12,s13,204",
    "owner/search-text-unlabeled": "org A text,204",
    "owner/search-unknown-key": "s5,s6,s7,s9,s11,s12,s13,204",
    "owner/task-annotation-annotated": "s1,s3,204",
    "owner/task-annotation-incomplete": "org A text,s0,s2,s4,s6,s7,s9,s10,s11,s12,s13,204",
    "owner/task-annotation-reviewed": "s5,s8,204",
    "owner/task-review-annotated": "s1,s3,204",
    "owner/task-review-incomplete": "org A text,s0,s2,s4,s6,s7,s9,s10,s11,s12,s13,204",
    "owner/task-review-reviewed": "s5,s8,204",
    "owner/task-supercheck-annotated": "s1,s3,204",
    "owner/task-supercheck-incomplete": "org A text,s0,s2,s4,s6,s7,s9,s10,s11,s12,s13,204",
    "owner/task-supercheck-reviewed": "s5,s8,204",
    "owner/unassigned-annotation": "org A text,s0,s2,s4,s6,s7,s9,s10,s11,s12,s13,204",
    "owner/unassigned-review": "s1,s3,204",
    "owner/unassigned-supercheck": "s5,s8,204",
    "rev2/ann-None-validated": "204",
    "rev2/ann-annotation-draft": "204",
    "rev2/ann-annotation-labeled": "204",
    "rev2/ann-annotation-nonsense": "204",
    "rev2/ann-annotation-skipped": "204",
    "rev2/ann-annotation-to_be_revised": "204",
    "rev2/ann-annotation-unlabeled": "204",
    "rev2/ann-review-accepted": "s11,204",
    "rev2/ann-review-unreviewed": "204",
    "rev2/ann-supercheck-unvalidated": "204",
    "rev2/ann-supercheck-validated": "204",
    "rev2/search-extra-first-has-it": "204",
    "rev2/search-extra-first-lacks-it": "204",
    "rev2/search-id": "204",
    "rev2/search-id-not-in-list": "204",
    "rev2/search-nothing": "204",
    "rev2/search-review": "204",
    "rev2/search-text": "204",
    "rev2/search-text-unlabeled": "204",
    "rev2/search-unknown-key": "204",
    "rev2/task-annotation-annotated": "204",
    "rev2/task-annotation-incomplete": "204",
    "rev2/task-annotation-reviewed": "204",
    "rev2/task-review-annotated": "204",
    "rev2/task-review-incomplete": "204",
    "rev2/task-review-reviewed": "204",
    "rev2/task-supercheck-annotated": "204",
    "rev2/task-supercheck-incomplete": "204",
    "rev2/task-supercheck-reviewed": "204",
    "rev2/unassigned-annotation": "204",
    "rev2/unassigned-review": "204",
    "rev2/unassigned-supercheck": "204",
    "reviewer/ann-None-validated": "204",
    "reviewer/ann-annotation-draft": "204",
    "reviewer/ann-annotation-labeled": "204",
    "reviewer/ann-annotation-nonsense": "204",
    "reviewer/ann-annotation-skipped": "204",
    "reviewer/ann-annotation-to_be_revised": "204",
    "reviewer/ann-annotation-unlabeled": "204",
    "reviewer/ann-review-accepted": "s6,s7,204",
    "reviewer/ann-review-unreviewed": "s5,204",
    "reviewer/ann-supercheck-unvalidated": "204",
    "reviewer/ann-supercheck-validated": "204",
    "reviewer/search-extra-first-has-it": "204",
    "reviewer/search-extra-first-lacks-it": "204",
    "reviewer/search-id": "204",
    "reviewer/search-id-not-in-list": "204",
    "reviewer/search-nothing": "204",
    "reviewer/search-review": "s6,204",
    "reviewer/search-text": "204",
    "reviewer/search-text-unlabeled": "204",
    "reviewer/search-unknown-key": "204",
    "reviewer/task-annotation-annotated": "204",
    "reviewer/task-annotation-incomplete": "204",
    "reviewer/task-annotation-reviewed": "204",
    "reviewer/task-review-annotated": "s3,204",
    "reviewer/task-review-incomplete": "org A text,204",
    "reviewer/task-review-reviewed": "204",
    "reviewer/task-supercheck-annotated": "204",
    "reviewer/task-supercheck-incomplete": "204",
    "reviewer/task-supercheck-reviewed": "204",
    "reviewer/unassigned-annotation": "204",
    "reviewer/unassigned-review": "s3,204",
    "reviewer/unassigned-supercheck": "204",
    "superuser/ann-None-validated": "s6,s7,204",
    "superuser/ann-annotation-draft": "s8,204",
    "superuser/ann-annotation-labeled": "s5,s6,s7,s9,s11,s12,s13,204",
    "superuser/ann-annotation-nonsense": "204",
    "superuser/ann-annotation-skipped": "s10,204",
    "superuser/ann-annotation-to_be_revised": "s9,204",
    "superuser/ann-annotation-unlabeled": "org A text,s0,s1,s2,s3,s4,204",
    "superuser/ann-review-accepted": "s6,s7,s11,s12,204",
    "superuser/ann-review-unreviewed": "s5,204",
    "superuser/ann-supercheck-unvalidated": "s5,s11,204",
    "superuser/ann-supercheck-validated": "s6,s7,204",
    "superuser/search-extra-first-has-it": "s6,204",
    "superuser/search-extra-first-lacks-it": "org A text,s0,s1,s2,s3,s4,204",
    "superuser/search-id": "s6,204",
    "superuser/search-id-not-in-list": "204",
    "superuser/search-nothing": "204",
    "superuser/search-review": "s6,204",
    "superuser/search-text": "s11,s12,s13,204",
    "superuser/search-text-unlabeled": "org A text,204",
    "superuser/search-unknown-key": "s5,s6,s7,s9,s11,s12,s13,204",
    "superuser/task-annotation-annotated": "s1,s3,204",
    "superuser/task-annotation-incomplete": "org A text,s0,s2,s4,s6,s7,s9,s10,s11,s12,s13,204",
    "superuser/task-annotation-reviewed": "s5,s8,204",
    "superuser/task-review-annotated": "s1,s3,204",
    "superuser/task-review-incomplete": "org A text,s0,s2,s4,s6,s7,s9,s10,s11,s12,s13,204",
    "superuser/task-review-reviewed": "s5,s8,204",
    "superuser/task-supercheck-annotated": "s1,s3,204",
    "superuser/task-supercheck-incomplete": "org A text,s0,s2,s4,s6,s7,s9,s10,s11,s12,s13,204",
    "superuser/task-supercheck-reviewed": "s5,s8,204",
    "superuser/unassigned-annotation": "org A text,s0,s2,s4,s6,s7,s9,s10,s11,s12,s13,204",
    "superuser/unassigned-review": "s1,s3,204",
    "superuser/unassigned-supercheck": "s5,s8,204",
}
GOLDEN_PULL = {
    "assign_new_review_tasks/annotator/num=1": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/annotator/num=100": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/annotator/num=3": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/annotator/num=4": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/annotator/num=None": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/checker/num=1": "200 Tasks assigned successfully | new=p3:checker:on-annotator | held=p10:reviewer:None p11:reviewer:None p3:checker:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/checker/num=100": "200 Tasks assigned successfully | new=p3:checker:on-annotator,p0:checker:on-annotator,p1:checker:on-annotator,p2:checker:on-annotator,p7:checker:on-annotator | held=p0:checker:None p10:reviewer:None p11:reviewer:None p1:checker:None p2:checker:None p3:checker:None p4:rev2:None p5:rev2:None p7:checker:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/checker/num=3": "200 Tasks assigned successfully | new=p3:checker:on-annotator,p0:checker:on-annotator,p1:checker:on-annotator | held=p0:checker:None p10:reviewer:None p11:reviewer:None p1:checker:None p3:checker:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/checker/num=4": "200 Tasks assigned successfully | new=p3:checker:on-annotator,p0:checker:on-annotator,p1:checker:on-annotator,p2:checker:on-annotator | held=p0:checker:None p10:reviewer:None p11:reviewer:None p1:checker:None p2:checker:None p3:checker:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/checker/num=None": "200 Tasks assigned successfully | new=p3:checker:on-annotator,p0:checker:on-annotator,p1:checker:on-annotator,p2:checker:on-annotator,p7:checker:on-annotator | held=p0:checker:None p10:reviewer:None p11:reviewer:None p1:checker:None p2:checker:None p3:checker:None p4:rev2:None p5:rev2:None p7:checker:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/chk2/num=1": "200 Tasks assigned successfully | new=p3:chk2:on-annotator | held=p10:reviewer:None p11:reviewer:None p3:chk2:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/chk2/num=100": "200 Tasks assigned successfully | new=p3:chk2:on-annotator,p0:chk2:on-annotator,p1:chk2:on-annotator,p2:chk2:on-annotator,p7:chk2:on-annotator | held=p0:chk2:None p10:reviewer:None p11:reviewer:None p1:chk2:None p2:chk2:None p3:chk2:None p4:rev2:None p5:rev2:None p7:chk2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/chk2/num=3": "200 Tasks assigned successfully | new=p3:chk2:on-annotator,p0:chk2:on-annotator,p1:chk2:on-annotator | held=p0:chk2:None p10:reviewer:None p11:reviewer:None p1:chk2:None p3:chk2:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/chk2/num=4": "200 Tasks assigned successfully | new=p3:chk2:on-annotator,p0:chk2:on-annotator,p1:chk2:on-annotator,p2:chk2:on-annotator | held=p0:chk2:None p10:reviewer:None p11:reviewer:None p1:chk2:None p2:chk2:None p3:chk2:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/chk2/num=None": "200 Tasks assigned successfully | new=p3:chk2:on-annotator,p0:chk2:on-annotator,p1:chk2:on-annotator,p2:chk2:on-annotator,p7:chk2:on-annotator | held=p0:chk2:None p10:reviewer:None p11:reviewer:None p1:chk2:None p2:chk2:None p3:chk2:None p4:rev2:None p5:rev2:None p7:chk2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/manager/num=1": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/manager/num=100": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/manager/num=3": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/manager/num=4": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/manager/num=None": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/other_owner/num=1": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/other_owner/num=100": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/other_owner/num=3": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/other_owner/num=4": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/other_owner/num=None": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/outsider/num=1": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/outsider/num=100": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/outsider/num=3": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/outsider/num=4": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/outsider/num=None": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/owner/num=1": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/owner/num=100": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/owner/num=3": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/owner/num=4": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/owner/num=None": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/rev2/num=1": "200 Tasks assigned successfully | new=p3:rev2:on-annotator | held=p10:reviewer:None p11:reviewer:None p3:rev2:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/rev2/num=100": "200 Tasks assigned successfully | new=p3:rev2:on-annotator,p0:rev2:on-annotator,p1:rev2:on-annotator,p2:rev2:on-annotator,p7:rev2:on-annotator | held=p0:rev2:None p10:reviewer:None p11:reviewer:None p1:rev2:None p2:rev2:None p3:rev2:None p4:rev2:None p5:rev2:None p7:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/rev2/num=3": "200 Tasks assigned successfully | new=p3:rev2:on-annotator,p0:rev2:on-annotator,p1:rev2:on-annotator | held=p0:rev2:None p10:reviewer:None p11:reviewer:None p1:rev2:None p3:rev2:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/rev2/num=4": "200 Tasks assigned successfully | new=p3:rev2:on-annotator,p0:rev2:on-annotator,p1:rev2:on-annotator,p2:rev2:on-annotator | held=p0:rev2:None p10:reviewer:None p11:reviewer:None p1:rev2:None p2:rev2:None p3:rev2:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/rev2/num=None": "200 Tasks assigned successfully | new=p3:rev2:on-annotator,p0:rev2:on-annotator,p1:rev2:on-annotator,p2:rev2:on-annotator,p7:rev2:on-annotator | held=p0:rev2:None p10:reviewer:None p11:reviewer:None p1:rev2:None p2:rev2:None p3:rev2:None p4:rev2:None p5:rev2:None p7:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/reviewer/num=1": "200 Tasks assigned successfully | new=p3:reviewer:on-annotator | held=p10:reviewer:None p11:reviewer:None p3:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/reviewer/num=100": "200 Tasks assigned successfully | new=p3:reviewer:on-annotator,p0:reviewer:on-annotator,p1:reviewer:on-annotator,p2:reviewer:on-annotator | held=p0:reviewer:None p10:reviewer:None p11:reviewer:None p1:reviewer:None p2:reviewer:None p3:reviewer:None p4:rev2:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/reviewer/num=3": "200 Tasks assigned successfully | new=p3:reviewer:on-annotator,p0:reviewer:on-annotator,p1:reviewer:on-annotator | held=p0:reviewer:None p10:reviewer:None p11:reviewer:None p1:reviewer:None p3:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/reviewer/num=4": "200 Tasks assigned successfully | new=p3:reviewer:on-annotator,p0:reviewer:on-annotator,p1:reviewer:on-annotator,p2:reviewer:on-annotator | held=p0:reviewer:None p10:reviewer:None p11:reviewer:None p1:reviewer:None p2:reviewer:None p3:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/reviewer/num=None": "200 Tasks assigned successfully | new=p3:reviewer:on-annotator,p0:reviewer:on-annotator,p1:reviewer:on-annotator,p2:reviewer:on-annotator | held=p0:reviewer:None p10:reviewer:None p11:reviewer:None p1:reviewer:None p2:reviewer:None p3:reviewer:None p4:rev2:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/superuser/num=1": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/superuser/num=100": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/superuser/num=3": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/superuser/num=4": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_review_tasks/superuser/num=None": "403 You are not assigned to review this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/annotator/num=1": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/annotator/num=100": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/annotator/num=3": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/annotator/num=4": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/annotator/num=None": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/checker/k=0": "403 Maximum supercheck tasks limit reached! | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/checker/k=30": "200 Tasks assigned successfully | new=p9:checker:on-reviewer | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:chk2 p9:reviewer:checker",
    "assign_new_supercheck_tasks/checker/num=1": "200 Tasks assigned successfully | new=p9:checker:on-reviewer | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:checker",
    "assign_new_supercheck_tasks/checker/num=100": "200 Tasks assigned successfully | new=p9:checker:on-reviewer,p10:checker:on-reviewer,p11:checker:on-reviewer | held=p10:reviewer:checker p11:reviewer:checker p5:rev2:None p8:reviewer:chk2 p9:reviewer:checker",
    "assign_new_supercheck_tasks/checker/num=3": "200 Tasks assigned successfully | new=p9:checker:on-reviewer,p10:checker:on-reviewer | held=p10:reviewer:checker p11:reviewer:None p5:rev2:None p8:reviewer:chk2 p9:reviewer:checker",
    "assign_new_supercheck_tasks/checker/num=4": "200 Tasks assigned successfully | new=p9:checker:on-reviewer,p10:checker:on-reviewer,p11:checker:on-reviewer | held=p10:reviewer:checker p11:reviewer:checker p5:rev2:None p8:reviewer:chk2 p9:reviewer:checker",
    "assign_new_supercheck_tasks/checker/num=None": "200 Tasks assigned successfully | new=p9:checker:on-reviewer,p10:checker:on-reviewer,p11:checker:on-reviewer | held=p10:reviewer:checker p11:reviewer:checker p5:rev2:None p8:reviewer:chk2 p9:reviewer:checker",
    "assign_new_supercheck_tasks/chk2/num=1": "200 Tasks assigned successfully | new=p9:chk2:on-reviewer | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:chk2",
    "assign_new_supercheck_tasks/chk2/num=100": "200 Tasks assigned successfully | new=p9:chk2:on-reviewer,p10:chk2:on-reviewer | held=p10:reviewer:chk2 p11:reviewer:None p5:rev2:None p8:reviewer:chk2 p9:reviewer:chk2",
    "assign_new_supercheck_tasks/chk2/num=3": "200 Tasks assigned successfully | new=p9:chk2:on-reviewer,p10:chk2:on-reviewer | held=p10:reviewer:chk2 p11:reviewer:None p5:rev2:None p8:reviewer:chk2 p9:reviewer:chk2",
    "assign_new_supercheck_tasks/chk2/num=4": "200 Tasks assigned successfully | new=p9:chk2:on-reviewer,p10:chk2:on-reviewer | held=p10:reviewer:chk2 p11:reviewer:None p5:rev2:None p8:reviewer:chk2 p9:reviewer:chk2",
    "assign_new_supercheck_tasks/chk2/num=None": "200 Tasks assigned successfully | new=p9:chk2:on-reviewer,p10:chk2:on-reviewer | held=p10:reviewer:chk2 p11:reviewer:None p5:rev2:None p8:reviewer:chk2 p9:reviewer:chk2",
    "assign_new_supercheck_tasks/manager/num=1": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/manager/num=100": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/manager/num=3": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/manager/num=4": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/manager/num=None": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/other_owner/num=1": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/other_owner/num=100": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/other_owner/num=3": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/other_owner/num=4": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/other_owner/num=None": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/outsider/num=1": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/outsider/num=100": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/outsider/num=3": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/outsider/num=4": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/outsider/num=None": "404 Not found. | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/owner/num=1": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/owner/num=100": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/owner/num=3": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/owner/num=4": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/owner/num=None": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/rev2/num=1": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/rev2/num=100": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/rev2/num=3": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/rev2/num=4": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/rev2/num=None": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/reviewer/num=1": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/reviewer/num=100": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/reviewer/num=3": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/reviewer/num=4": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/reviewer/num=None": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/superuser/num=1": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/superuser/num=100": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/superuser/num=3": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/superuser/num=4": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
    "assign_new_supercheck_tasks/superuser/num=None": "403 You are not assigned to supercheck this project | new= | held=p10:reviewer:None p11:reviewer:None p5:rev2:None p8:reviewer:None p9:reviewer:None",
}


def bound_statements(milliseconds=10000):
    """The broken plans did not finish in reasonable time; a bound makes the test fail instead of stall."""
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = %s", [milliseconds])


class NextWithoutStatistics(TenantTestCase):
    COUNT = 300

    def setUp(self):
        super().setUp()
        Project.objects.filter(pk=self.project_a.pk).update(project_stage=3)
        self.tasks = Task.objects.bulk_create(
            [Task(project_id=self.project_a, data={"text": f"t{i}"}, task_status="reviewed") for i in range(self.COUNT)]
        )
        parents = [None] * self.COUNT
        for user, kind, state in (
            (self.annotator, 1, "labeled"), (self.reviewer, 2, "accepted"), (self.checker, 3, "validated")
        ):
            parents = Annotation.objects.bulk_create(
                [
                    Annotation(task=t, result=[], completed_by=user, annotation_type=kind, annotation_status=state,
                               parent_annotation=p)
                    for t, p in zip(self.tasks, parents)
                ]
            )
        stale_statistics(self)
        bound_statements()

    def assert_walks(self, user, mode, state):
        client = self.client_for(user)
        url = f"/projects/{self.project_a.id}/next/"
        body = {"mode": mode, "annotation_status": state}
        first = client.post(url, body, format="json")
        self.assertEqual(first.status_code, 200, first.content[:200])
        self.assertEqual(first.json()["id"], self.tasks[0].id)
        second = client.post(url, {**body, "current_task_id": first.json()["id"]}, format="json")
        self.assertEqual(second.status_code, 200, second.content[:200])
        self.assertEqual(second.json()["id"], self.tasks[1].id)

    def test_the_annotators_next_task_does_not_run_away(self):
        self.assert_walks(self.annotator, "annotation", "labeled")

    def test_the_managers_next_task_does_not_run_away(self):
        self.assert_walks(self.manager, "annotation", "labeled")

    def test_the_reviewers_next_task_does_not_run_away(self):
        self.assert_walks(self.reviewer, "review", "accepted")

    def test_the_super_checkers_next_task_does_not_run_away(self):
        self.assert_walks(self.checker, "supercheck", "validated")


class PullWithoutStatistics(TenantTestCase):
    COUNT = 2000

    def setUp(self):
        super().setUp()
        Project.objects.filter(pk=self.project_a.pk).update(project_stage=3, k_value=100)
        self.rev2 = self.make_user("rev2@a.test", User.REVIEWER)
        self.chk2 = self.make_user("chk2@a.test", User.SUPER_CHECKER)
        self.project_a.annotation_reviewers.add(self.rev2)
        self.project_a.review_supercheckers.add(self.chk2)

    def seed(self, state, reviewed):
        tasks = Task.objects.bulk_create(
            [Task(project_id=self.project_a, data={"text": f"t{i}"}, task_status=state) for i in range(self.COUNT)]
        )
        annotations = Annotation.objects.bulk_create(
            [Annotation(task=t, result=[], completed_by=self.annotator, annotation_status="labeled") for t in tasks]
        )
        Task.annotation_users.through.objects.bulk_create(
            [Task.annotation_users.through(task_id=t.pk, user_id=self.annotator.pk) for t in tasks]
        )
        if reviewed:
            Annotation.objects.bulk_create(
                [
                    Annotation(task=t, result=[], completed_by=self.reviewer, annotation_type=2,
                               annotation_status="accepted", parent_annotation=a)
                    for t, a in zip(tasks, annotations)
                ]
            )
        stale_statistics(self)
        # the pulls also ask who annotated a task: the assignment table is as unknown as the other two
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE pg_class SET reltuples = 0, relpages = 5 WHERE relname = 'tasks_task_annotation_users'"
            )
            cursor.execute("DELETE FROM pg_statistic WHERE starelid = 'tasks_task_annotation_users'::regclass")
        bound_statements()

    def pull(self, user, route, field):
        response = self.client_for(user).post(f"/projects/{self.project_a.id}/{route}/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.content[:200])
        self.assertEqual(Task.objects.filter(**{field: user}).count(), 10)  # the default batch of a project

    def test_the_review_pull_does_not_run_away(self):
        self.seed("annotated", reviewed=False)
        self.pull(self.rev2, "assign_new_review_tasks", "review_user")

    def test_the_super_check_pull_does_not_run_away(self):
        self.seed("reviewed", reviewed=True)
        self.pull(self.chk2, "assign_new_supercheck_tasks", "super_check_user")


class PullWithOnlyAnnotationStatisticsStale(TenantTestCase):
    """Only ``tasks_annotation`` unknown: its seq scan looked for every row in the list of eligible ids one id after
    the other (rows x ids). A row that is not eligible pays for the whole list, so there are many of those."""

    ELIGIBLE = 10000
    OTHERS = 100000

    def setUp(self):
        super().setUp()
        Project.objects.filter(pk=self.project_a.pk).update(project_stage=3, k_value=100)
        self.rev2 = self.make_user("rev2@a.test", User.REVIEWER)
        self.chk2 = self.make_user("chk2@a.test", User.SUPER_CHECKER)
        self.project_a.annotation_reviewers.add(self.rev2)
        self.project_a.review_supercheckers.add(self.chk2)

    def seed(self, state, user, kind):
        """ELIGIBLE tasks in ``state`` and OTHERS tasks nobody can pull, each with one annotation of type ``kind``."""
        tasks = Task.objects.bulk_create(
            [Task(project_id=self.project_a, data={"text": f"t{i}"}, task_status=state) for i in range(self.ELIGIBLE)]
        )
        annotations = Annotation.objects.bulk_create(
            [Annotation(task=t, result=[], completed_by=user, annotation_type=kind) for t in tasks]
        )
        # the others are copies of the last task and its annotation, made by the database (quicker than the ORM)
        with connection.cursor() as cursor:
            cursor.execute(
                "WITH copy AS (INSERT INTO tasks_task SELECT r.* FROM tasks_task t CROSS JOIN generate_series(1, %s) n "
                "CROSS JOIN LATERAL jsonb_populate_record(t, jsonb_build_object("
                "'id', nextval(pg_get_serial_sequence('tasks_task', 'id')), 'task_status', 'incomplete', "
                "'metadata_json', n)) r "
                "WHERE t.id = %s RETURNING id) "
                "INSERT INTO tasks_annotation SELECT r.* FROM tasks_annotation a CROSS JOIN copy "
                "CROSS JOIN LATERAL jsonb_populate_record(a, jsonb_build_object("
                "'id', nextval(pg_get_serial_sequence('tasks_annotation', 'id')), 'task_id', copy.id)) r "
                "WHERE a.id = %s",
                [self.OTHERS, tasks[-1].pk, annotations[-1].pk],
            )
            cursor.execute("SHOW is_superuser")
            if cursor.fetchone()[0] != "on":
                self.skipTest("the catalog can only be changed by a superuser (the test stack's user is one)")
            cursor.execute("UPDATE pg_class SET reltuples = 0, relpages = 5 WHERE relname = 'tasks_annotation'")
            cursor.execute("DELETE FROM pg_statistic WHERE starelid = 'tasks_annotation'::regclass")

    def pull(self, user, route, field):
        # here the linear search takes about 1.5 s and the hashed ids 0.02 s; on larger projects the first passes the
        # lock of a pull (PROJECT_LOCK_TTL, 5 s)
        bound_statements(500)
        response = self.client_for(user).post(f"/projects/{self.project_a.id}/{route}/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.content[:200])
        # only the pull is bounded: the deferred foreign key checks of all those rows run when the test ends
        bound_statements(0)
        self.assertEqual(Task.objects.filter(**{field: user}).count(), 10)

    def test_the_review_pull_stays_quick(self):
        self.seed("annotated", self.annotator, 1)
        self.pull(self.rev2, "assign_new_review_tasks", "review_user")

    def test_the_super_check_pull_stays_quick(self):
        # the pull reads the reviewers' annotations
        self.seed("reviewed", self.reviewer, 2)
        self.pull(self.chk2, "assign_new_supercheck_tasks", "super_check_user")


class Fixture(TenantTestCase):
    def setUp(self):
        super().setUp()
        Project.objects.filter(pk=self.project_a.pk).update(project_stage=3, k_value=100)
        self.chk2 = self.make_user("chk2@a.test", User.SUPER_CHECKER)
        self.rev2 = self.make_user("rev2@a.test", User.REVIEWER)
        self.project_a.annotators.add(self.chk2, self.rev2)
        self.project_a.annotation_reviewers.add(self.chk2, self.rev2)
        self.project_a.review_supercheckers.add(self.chk2)

    def everyone(self):
        return {
            "annotator": self.annotator, "reviewer": self.reviewer, "rev2": self.rev2, "checker": self.checker,
            "chk2": self.chk2, "manager": self.manager, "owner": self.owner, "superuser": self.superuser,
            "outsider": self.outsider, "other_owner": self.other_owner,
        }


class NextResultsUnchanged(Fixture):
    """Every task each role is handed by the next-task endpoint, walked with ``current_task_id`` until there is none,
    recorded on master (GOLDEN_NEXT) and compared now."""

    def setUp(self):
        super().setUp()
        names = [f"s{i}" for i in range(14)]
        # ``extra`` is a key of some tasks only: the searchable keys are those of the first task of the list
        tasks = Task.objects.bulk_create(
            [
                Task(project_id=self.project_a, task_status="incomplete",
                     data={"text": n, "extra": f"x-{n}"} if n in ("s5", "s6", "s12") else {"text": n})
                for n in names
            ]
        )
        self.tasks = dict(zip(names, tasks))
        states = ["unlabeled"] * 5 + ["labeled"] * 3 + ["draft", "to_be_revised", "skipped"] + ["labeled"] * 3
        first = {}
        for n, state in zip(names, states):
            first[n] = Annotation.objects.create(
                task=self.tasks[n], result=[], completed_by=self.annotator, annotation_status=state
            )
        # two annotators on one task (the manager's list must hand it out once), and another annotator's tasks
        for n, state in (("s0", "unlabeled"), ("s5", "labeled"), ("s9", "labeled")):
            Annotation.objects.create(task=self.tasks[n], result=[], completed_by=self.outsider, annotation_status=state)
        reviews = {}
        for n, user, state in (
            ("s5", self.reviewer, "unreviewed"), ("s6", self.reviewer, "accepted"),
            ("s7", self.reviewer, "accepted"), ("s11", self.rev2, "accepted"), ("s12", self.checker, "accepted"),
        ):
            reviews[n] = Annotation.objects.create(
                task=self.tasks[n], result=[], completed_by=user, annotation_type=2,
                annotation_status=state, parent_annotation=first[n],
            )
        for n, user, state in (
            ("s5", self.checker, "unvalidated"), ("s6", self.checker, "validated"),
            ("s7", self.chk2, "validated"), ("s11", self.chk2, "unvalidated"),
        ):
            Annotation.objects.create(
                task=self.tasks[n], result=[], completed_by=user, annotation_type=3,
                annotation_status=state, parent_annotation=reviews[n],
            )
        # the plain ``task_status`` and unassigned branches of the endpoint
        for n, state in (("s1", "annotated"), ("s3", "annotated"), ("s5", "reviewed"), ("s8", "reviewed")):
            Task.objects.filter(pk=self.tasks[n].pk).update(task_status=state)
        for n in ("s0", "s1", "s2", "s3"):
            self.tasks[n].annotation_users.add(self.annotator)
        Task.objects.filter(pk=self.tasks["s3"].pk).update(review_user=self.reviewer)
        Task.objects.filter(pk=self.tasks["s8"].pk).update(super_check_user=self.checker)
        # rewritten rows move to the end of the table: the heap order is not the id order
        for n in ("s0", "s5"):
            Task.objects.filter(pk=self.tasks[n].pk).update(metadata_json={"moved": True})
        # another project's annotation must never be handed out
        Annotation.objects.filter(pk=self.annotation_b.pk).update(annotation_status="labeled")

    def queries(self):
        """name -> (query string, body)"""
        out = {}
        for mode, state in (
            ("annotation", "unlabeled"), ("annotation", "labeled"), ("annotation", "draft"),
            ("annotation", "to_be_revised"), ("annotation", "skipped"), ("annotation", "nonsense"),
            ("review", "unreviewed"), ("review", "accepted"),
            ("supercheck", "unvalidated"), ("supercheck", "validated"),
            (None, "validated"),
        ):
            body = {"annotation_status": state}
            if mode:
                body["mode"] = mode
            out[f"ann-{mode}-{state}"] = ("", body)
        labeled = {"mode": "annotation", "annotation_status": "labeled"}
        unlabeled = {"mode": "annotation", "annotation_status": "unlabeled"}
        out["search-text"] = ("search_text=s1", labeled)
        out["search-text-unlabeled"] = ("search_text=org", unlabeled)
        out["search-nothing"] = ("search_text=zzz", labeled)
        out["search-id"] = (f"search_id={self.tasks['s6'].id}", labeled)
        out["search-id-not-in-list"] = (f"search_id={self.tasks['s1'].id}", labeled)
        out["search-extra-first-has-it"] = ("search_extra=x-s6", labeled)
        out["search-extra-first-lacks-it"] = ("search_extra=x-s6", unlabeled)
        out["search-unknown-key"] = ("search_project_id__created_by__password=pbkdf2", labeled)
        out["search-review"] = ("search_text=s6", {"mode": "review", "annotation_status": "accepted"})
        for mode in ("annotation", "review", "supercheck"):
            for state in ("annotated", "reviewed", "incomplete"):
                out[f"task-{mode}-{state}"] = ("", {"mode": mode, "task_status": state})
            out[f"unassigned-{mode}"] = ("", {"mode": mode})
        return out

    def walk(self, client, query, body):
        by_id = dict(Task.objects.values_list("id", "data__text"))
        url = f"/projects/{self.project_a.id}/next/" + (f"?{query}" if query else "")
        seen, current = [], None
        for _ in range(len(by_id) + 2):
            data = body if current is None else {**body, "current_task_id": current}
            response = client.post(url, data, format="json")
            if response.status_code != 200:
                return ",".join(seen + [str(response.status_code)])
            current = response.json()["id"]
            seen.append(by_id[current])
        self.fail(f"the walk does not end: {seen}")

    def snapshot(self):
        out = {}
        for uname, user in self.everyone().items():
            client = self.client_for(user)
            for qname, (query, body) in self.queries().items():
                out[f"{uname}/{qname}"] = self.walk(client, query, body)
        for stage in (1, 2):
            Project.objects.filter(pk=self.project_a.pk).update(project_stage=stage)
            for mode, state in (("review", "accepted"), ("supercheck", "validated")):
                out[f"manager/stage{stage}-{mode}"] = self.walk(
                    self.client_for(self.manager), "", {"mode": mode, "annotation_status": state}
                )
        Project.objects.filter(pk=self.project_a.pk).update(project_stage=3)
        return out

    def test_every_role_is_handed_what_it_was_handed_before(self):
        snapshot = self.snapshot()
        if os.environ.get("RECORD_GOLDEN"):
            print("NEXT-BEGIN\n" + json.dumps(snapshot, indent=1, sort_keys=True) + "\nNEXT-END")
            return
        self.assertEqual(sorted(snapshot), sorted(GOLDEN_NEXT))
        for key in sorted(GOLDEN_NEXT):
            self.assertEqual(snapshot[key], GOLDEN_NEXT[key], key)
        # a golden of empty walks would prove nothing
        filled = {k.split("/")[0] for k, v in snapshot.items() if v.startswith(("s", "org"))}
        for role in ("annotator", "reviewer", "checker", "chk2", "manager", "owner", "superuser"):
            self.assertIn(role, filled)
        self.assertGreater(sum(v.count(",") > 1 for v in snapshot.values()), 40)


class AnnotationsOfTaskIds(TenantTestCase):
    def test_the_given_tasks_only_and_none_for_no_ids(self):
        self.assertEqual(list(annotations_of_task_ids([])), [])
        self.assertEqual(list(annotations_of_task_ids([self.task_a.pk])), [self.annotation_a])


class PullResultsUnchanged(Fixture):
    """Which tasks a review or super check pull assigns, in which order and on top of which annotation, recorded on
    master (GOLDEN_PULL) and compared now. Every pull is rolled back, so each one starts from the same state."""

    T0 = datetime(2030, 1, 1, tzinfo=timezone.utc)

    def setUp(self):
        super().setUp()
        names = [f"p{i}" for i in range(12)]
        tasks = Task.objects.bulk_create(
            [Task(project_id=self.project_a, data={"text": n}, task_status="annotated") for n in names]
        )
        self.tasks = dict(zip(names, tasks))
        # p0-p7 wait for a review, p8-p11 for a super check
        Task.objects.filter(pk__in=[self.tasks[n].pk for n in names[8:]]).update(task_status="reviewed")
        first = {}
        for n in names:
            first[n] = self.annotation(n, self.annotator, 1, "labeled", None)
            self.tasks[n].annotation_users.add(self.annotator)
        # a task with two annotator annotations (it appears twice in the ordered list of the pull)
        second = self.annotation("p1", self.outsider, 1, "labeled", None)
        self.tasks["p1"].annotation_users.add(self.outsider)
        # not eligible: already with a reviewer, not annotated yet, annotated by the caller, another project
        Task.objects.filter(pk=self.tasks["p5"].pk).update(review_user=self.rev2)
        Task.objects.filter(pk=self.tasks["p6"].pk).update(task_status="incomplete")
        self.tasks["p7"].annotation_users.add(self.reviewer)
        Task.objects.filter(pk=self.task_b.pk).update(task_status="annotated")
        # p4 has a review annotation already but no reviewer on the task: the pull hands it back to its author
        returned = self.annotation("p4", self.rev2, 2, "unreviewed", first["p4"])
        reviews = {}
        for n in names[8:]:
            reviews[n] = self.annotation(n, self.reviewer, 2, "accepted", first[n])
            Task.objects.filter(pk=self.tasks[n].pk).update(review_user=self.reviewer)
        self.tasks["p11"].annotation_users.add(self.chk2)
        # one stage on: p8 has a super check annotation already but no super checker on the task
        checked = self.annotation("p8", self.chk2, 3, "unvalidated", reviews["p8"])
        # newest first: p3, then p0 p1 p2 at the SAME time (a tie), then the rest; p1's second annotation is older
        ages = {"p3": 0, "p0": 1, "p1": 1, "p2": 1, "p4": 2, "p5": 3, "p6": 4, "p7": 5, "p9": 6, "p8": 7, "p10": 7,
                "p11": 8}
        for n, age in ages.items():
            Annotation.objects.filter(task=self.tasks[n]).update(updated_at=self.T0 - timedelta(hours=age))
        Annotation.objects.filter(pk=second.pk).update(updated_at=self.T0 - timedelta(hours=9))
        # newer than everything else: a pull is ordered by the times of the stage below it only, so neither of these
        # two moves its task to the front
        Annotation.objects.filter(pk__in=[returned.pk, checked.pk]).update(updated_at=self.T0 + timedelta(hours=1))
        # rewritten rows move to the end of the table: the heap order is not the id order
        Annotation.objects.filter(task=self.tasks["p0"]).update(annotation_notes="moved")

    def annotation(self, name, user, kind, state, parent):
        return Annotation.objects.create(
            task=self.tasks[name], result=[], completed_by=user, annotation_type=kind,
            annotation_status=state, parent_annotation=parent,
        )

    def pull(self, user, route, num_tasks, k_value):
        savepoint = transaction.savepoint()
        try:
            Project.objects.filter(pk=self.project_a.pk).update(k_value=k_value)
            before = set(Annotation.objects.values_list("pk", flat=True))
            body = {} if num_tasks is None else {"num_tasks": num_tasks}
            response = self.client_for(user).post(f"/projects/{self.project_a.id}/{route}/", body, format="json")
            new = [
                f"{a.task.data['text']}:{a.completed_by.username}:on-{a.parent_annotation.completed_by.username}"
                for a in Annotation.objects.exclude(pk__in=before).order_by("pk")
            ]
            assigned = sorted(
                f"{t.data['text']}:{t.review_user and t.review_user.username}:"
                f"{t.super_check_user and t.super_check_user.username}"
                for t in Task.objects.filter(pk__in=[t.pk for t in self.tasks.values()])
                if t.review_user or t.super_check_user
            )
            message = response.json().get("message") or response.json().get("detail")
            return f"{response.status_code} {message} | new={','.join(new)} | held={' '.join(assigned)}"
        finally:
            transaction.savepoint_rollback(savepoint)

    def snapshot(self):
        out = {}
        for route in ("assign_new_review_tasks", "assign_new_supercheck_tasks"):
            for uname, user in self.everyone().items():
                for num_tasks in (None, 1, 3, 4, 100):
                    out[f"{route}/{uname}/num={num_tasks}"] = self.pull(user, route, num_tasks, 100)
        for k_value in (0, 30):
            out[f"assign_new_supercheck_tasks/checker/k={k_value}"] = self.pull(
                self.checker, "assign_new_supercheck_tasks", 100, k_value
            )
        return out

    def test_every_pull_assigns_what_it_assigned_before(self):
        snapshot = self.snapshot()
        if os.environ.get("RECORD_GOLDEN"):
            print("PULL-BEGIN\n" + json.dumps(snapshot, indent=1, sort_keys=True) + "\nPULL-END")
            return
        self.assertEqual(sorted(snapshot), sorted(GOLDEN_PULL))
        for key in sorted(GOLDEN_PULL):
            self.assertEqual(snapshot[key], GOLDEN_PULL[key], key)
        # a golden of refusals would prove nothing
        self.assertGreater(sum("new=p" in v for v in snapshot.values()), 15)

    def test_tasks_annotated_at_the_same_time_are_pulled_in_task_id_order(self):
        for count, expected in ((2, ["p3", "p0"]), (3, ["p3", "p0", "p1"]), (4, ["p3", "p0", "p1", "p2"])):
            result = self.pull(self.reviewer, "assign_new_review_tasks", count, 100)
            new = result.split("new=")[1].split(" |")[0]
            self.assertEqual([row.split(":")[0] for row in new.split(",")], expected, result)
