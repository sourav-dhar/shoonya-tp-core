"""``GET /task/``: the annotation, review and super check lists must not depend on the statistics of Postgres, and
the rewrite of their queries (``tasks_with_annotations_in`` / ``annotations_of_tasks``) must not change who sees what.

The stall of the test suite (parked item P16): the lists built the task set with ``Task.objects.filter(
annotations__in=ann).distinct()`` and filtered the annotations again with ``ann.filter(task__in=<that>)``, a
``DISTINCT`` inside an ``IN`` inside an ``IN``. A table that autovacuum visited while a test had inserted (and not
yet committed) its rows is left with ``relpages > 0`` and ``reltuples = 0``, and without any ``ANALYZE`` (the
rolled back rows never count towards the analyze threshold). The planner then believes every table holds one row,
runs the ``DISTINCT`` part as the inner side of a nested loop and starts it again for every outer row: 300 tasks
took more than 20 s (minutes with a few hundred more), 250 took 10 s. The same statistics describe a table that
was vacuumed while empty and then filled by one bulk load (a new project) until the autovacuum ``ANALYZE`` of
the table runs."""
import json
import os

from django.db import connection

from projects.models import Project
from tasks.models import Annotation, Task
from users.models import User

from .helpers import TenantTestCase

# what the lists answered BEFORE the rewrite, per (user, query), recorded on the code of master (see test below)
GOLDEN = {
    "annotator/ann-editable": "200 total=0 ",
    "annotator/ann-labeled": "200 total=2 s5:labeled:user_mail=annotator@a.test | s6:labeled:user_mail=annotator@a.test",
    "annotator/ann-many": "200 total=10 org A text:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=annotator@a.test | s1:unlabeled:user_mail=annotator@a.test | s2:unlabeled:user_mail=annotator@a.test | s3:unlabeled:user_mail=annotator@a.test | s4:unlabeled:user_mail=annotator@a.test | s5:labeled:user_mail=annotator@a.test | s6:labeled:user_mail=annotator@a.test | s7:draft:user_mail=annotator@a.test | s9:skipped:user_mail=annotator@a.test",
    "annotator/ann-not-editable": "200 total=2 s5:labeled:user_mail=annotator@a.test | s6:labeled:user_mail=annotator@a.test",
    "annotator/ann-rejected": "200 total=2 s5:labeled:user_mail=annotator@a.test | s7:draft:user_mail=annotator@a.test",
    "annotator/ann-req-user": "200 total=6 org A text:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=annotator@a.test | s1:unlabeled:user_mail=annotator@a.test | s2:unlabeled:user_mail=annotator@a.test | s3:unlabeled:user_mail=annotator@a.test | s4:unlabeled:user_mail=annotator@a.test",
    "annotator/ann-search": "200 total=1 s1:unlabeled:user_mail=annotator@a.test",
    "annotator/ann-search-id": "200 total=1 s2:unlabeled:user_mail=annotator@a.test",
    "annotator/ann-unlabeled": "200 total=6 org A text:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=annotator@a.test | s1:unlabeled:user_mail=annotator@a.test | s2:unlabeled:user_mail=annotator@a.test | s3:unlabeled:user_mail=annotator@a.test | s4:unlabeled:user_mail=annotator@a.test",
    "annotator/chk-many": "200 total=0 ",
    "annotator/chk-search": "200 total=0 ",
    "annotator/chk-tied": "200 total=0 ",
    "annotator/chk-unvalidated": "200 total=0 ",
    "annotator/rev-editable": "200 total=0 ",
    "annotator/rev-many": "200 total=0 ",
    "annotator/rev-not-editable": "200 total=0 ",
    "annotator/rev-rejected": "200 total=0 ",
    "annotator/rev-search": "200 total=0 ",
    "annotator/rev-unreviewed": "200 total=0 ",
    "checker/ann-editable": "200 total=0 ",
    "checker/ann-labeled": "200 total=0 ",
    "checker/ann-many": "200 total=0 ",
    "checker/ann-not-editable": "200 total=0 ",
    "checker/ann-rejected": "200 total=0 ",
    "checker/ann-req-user": "200 total=0 ",
    "checker/ann-search": "200 total=0 ",
    "checker/ann-search-id": "200 total=0 ",
    "checker/ann-unlabeled": "200 total=0 ",
    "checker/chk-many": "200 total=3 s5:None:annotator_username=annotator,reviewer_username=reviewer,user_mail=checker@a.test | s6:None:annotator_username=annotator,reviewer_username=reviewer,user_mail=checker@a.test | s8:None:annotator_username=annotator,reviewer_username=reviewer,user_mail=checker@a.test",
    "checker/chk-search": "200 total=1 s8:None:annotator_username=annotator,reviewer_username=reviewer,user_mail=checker@a.test",
    "checker/chk-tied": "200 total=1 s5:None:annotator_username=annotator,reviewer_username=reviewer,user_mail=checker@a.test",
    "checker/chk-unvalidated": "200 total=2 s5:None:annotator_username=annotator,reviewer_username=reviewer,user_mail=checker@a.test | s8:None:annotator_username=annotator,reviewer_username=reviewer,user_mail=checker@a.test",
    "checker/rev-editable": "200 total=0 ",
    "checker/rev-many": "200 total=0 ",
    "checker/rev-not-editable": "200 total=0 ",
    "checker/rev-rejected": "200 total=0 ",
    "checker/rev-search": "200 total=0 ",
    "checker/rev-unreviewed": "200 total=0 ",
    "chk2/ann-editable": "200 total=0 ",
    "chk2/ann-labeled": "200 total=0 ",
    "chk2/ann-many": "200 total=0 ",
    "chk2/ann-not-editable": "200 total=0 ",
    "chk2/ann-rejected": "200 total=0 ",
    "chk2/ann-req-user": "200 total=0 ",
    "chk2/ann-search": "200 total=0 ",
    "chk2/ann-search-id": "200 total=0 ",
    "chk2/ann-unlabeled": "200 total=0 ",
    "chk2/chk-many": "200 total=1 s5:None:annotator_username=annotator,reviewer_username=reviewer,user_mail=chk2@a.test",
    "chk2/chk-search": "200 total=0 ",
    "chk2/chk-tied": "200 total=1 s5:None:annotator_username=annotator,reviewer_username=reviewer,user_mail=chk2@a.test",
    "chk2/chk-unvalidated": "200 total=1 s5:None:annotator_username=annotator,reviewer_username=reviewer,user_mail=chk2@a.test",
    "chk2/rev-editable": "200 total=0 ",
    "chk2/rev-many": "200 total=0 ",
    "chk2/rev-not-editable": "200 total=0 ",
    "chk2/rev-rejected": "200 total=0 ",
    "chk2/rev-search": "200 total=0 ",
    "chk2/rev-unreviewed": "200 total=0 ",
    "manager/ann-editable": "200 total=2 s5:labeled:user_mail=annotator@a.test | s6:labeled:user_mail=annotator@a.test",
    "manager/ann-labeled": "200 total=2 s5:labeled:user_mail=annotator@a.test | s6:labeled:user_mail=annotator@a.test",
    "manager/ann-many": "200 total=12 org A text:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=outsider@a.test | s1:unlabeled:user_mail=annotator@a.test | s2:unlabeled:user_mail=annotator@a.test | s3:unlabeled:user_mail=annotator@a.test | s4:unlabeled:user_mail=annotator@a.test | s5:labeled:user_mail=annotator@a.test | s5:unlabeled:user_mail=outsider@a.test | s6:labeled:user_mail=annotator@a.test | s7:draft:user_mail=annotator@a.test | s9:skipped:user_mail=annotator@a.test",
    "manager/ann-not-editable": "200 total=2 s5:labeled:user_mail=annotator@a.test | s6:labeled:user_mail=annotator@a.test",
    "manager/ann-rejected": "200 total=2 s5:labeled:user_mail=annotator@a.test | s7:draft:user_mail=annotator@a.test",
    "manager/ann-req-user": "200 total=6 org A text:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=annotator@a.test | s1:unlabeled:user_mail=annotator@a.test | s2:unlabeled:user_mail=annotator@a.test | s3:unlabeled:user_mail=annotator@a.test | s4:unlabeled:user_mail=annotator@a.test",
    "manager/ann-search": "200 total=1 s1:unlabeled:user_mail=annotator@a.test",
    "manager/ann-search-id": "200 total=1 s2:unlabeled:user_mail=annotator@a.test",
    "manager/ann-unlabeled": "200 total=8 org A text:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=outsider@a.test | s1:unlabeled:user_mail=annotator@a.test | s2:unlabeled:user_mail=annotator@a.test | s3:unlabeled:user_mail=annotator@a.test | s4:unlabeled:user_mail=annotator@a.test | s5:unlabeled:user_mail=outsider@a.test",
    "manager/chk-many": "200 total=4 s5:None:user_mail=checker@a.test | s5:None:user_mail=chk2@a.test | s6:None:user_mail=checker@a.test | s8:None:user_mail=checker@a.test",
    "manager/chk-search": "200 total=1 s8:None:user_mail=checker@a.test",
    "manager/chk-tied": "200 total=2 s5:None:user_mail=checker@a.test | s5:None:user_mail=chk2@a.test",
    "manager/chk-unvalidated": "200 total=3 s5:None:user_mail=checker@a.test | s5:None:user_mail=chk2@a.test | s8:None:user_mail=checker@a.test",
    "manager/rev-editable": "200 total=3 s5:None:user_mail=reviewer@a.test | s6:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "manager/rev-many": "200 total=4 s5:None:user_mail=reviewer@a.test | s6:None:user_mail=reviewer@a.test | s7:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "manager/rev-not-editable": "200 total=3 s5:None:user_mail=reviewer@a.test | s6:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "manager/rev-rejected": "200 total=2 s5:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "manager/rev-search": "200 total=1 s6:None:user_mail=reviewer@a.test",
    "manager/rev-unreviewed": "200 total=2 s5:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "other_owner/ann-editable": "400",
    "other_owner/ann-labeled": "400",
    "other_owner/ann-many": "400",
    "other_owner/ann-not-editable": "400",
    "other_owner/ann-rejected": "400",
    "other_owner/ann-req-user": "400",
    "other_owner/ann-search": "400",
    "other_owner/ann-search-id": "400",
    "other_owner/ann-unlabeled": "400",
    "other_owner/chk-many": "400",
    "other_owner/chk-search": "400",
    "other_owner/chk-tied": "400",
    "other_owner/chk-unvalidated": "400",
    "other_owner/rev-editable": "400",
    "other_owner/rev-many": "400",
    "other_owner/rev-not-editable": "400",
    "other_owner/rev-rejected": "400",
    "other_owner/rev-search": "400",
    "other_owner/rev-unreviewed": "400",
    "outsider/ann-editable": "400",
    "outsider/ann-labeled": "400",
    "outsider/ann-many": "400",
    "outsider/ann-not-editable": "400",
    "outsider/ann-rejected": "400",
    "outsider/ann-req-user": "400",
    "outsider/ann-search": "400",
    "outsider/ann-search-id": "400",
    "outsider/ann-unlabeled": "400",
    "outsider/chk-many": "400",
    "outsider/chk-search": "400",
    "outsider/chk-tied": "400",
    "outsider/chk-unvalidated": "400",
    "outsider/rev-editable": "400",
    "outsider/rev-many": "400",
    "outsider/rev-not-editable": "400",
    "outsider/rev-rejected": "400",
    "outsider/rev-search": "400",
    "outsider/rev-unreviewed": "400",
    "owner/ann-editable": "200 total=2 s5:labeled:user_mail=annotator@a.test | s6:labeled:user_mail=annotator@a.test",
    "owner/ann-labeled": "200 total=2 s5:labeled:user_mail=annotator@a.test | s6:labeled:user_mail=annotator@a.test",
    "owner/ann-many": "200 total=12 org A text:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=outsider@a.test | s1:unlabeled:user_mail=annotator@a.test | s2:unlabeled:user_mail=annotator@a.test | s3:unlabeled:user_mail=annotator@a.test | s4:unlabeled:user_mail=annotator@a.test | s5:labeled:user_mail=annotator@a.test | s5:unlabeled:user_mail=outsider@a.test | s6:labeled:user_mail=annotator@a.test | s7:draft:user_mail=annotator@a.test | s9:skipped:user_mail=annotator@a.test",
    "owner/ann-not-editable": "200 total=2 s5:labeled:user_mail=annotator@a.test | s6:labeled:user_mail=annotator@a.test",
    "owner/ann-rejected": "200 total=2 s5:labeled:user_mail=annotator@a.test | s7:draft:user_mail=annotator@a.test",
    "owner/ann-req-user": "200 total=6 org A text:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=annotator@a.test | s1:unlabeled:user_mail=annotator@a.test | s2:unlabeled:user_mail=annotator@a.test | s3:unlabeled:user_mail=annotator@a.test | s4:unlabeled:user_mail=annotator@a.test",
    "owner/ann-search": "200 total=1 s1:unlabeled:user_mail=annotator@a.test",
    "owner/ann-search-id": "200 total=1 s2:unlabeled:user_mail=annotator@a.test",
    "owner/ann-unlabeled": "200 total=8 org A text:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=outsider@a.test | s1:unlabeled:user_mail=annotator@a.test | s2:unlabeled:user_mail=annotator@a.test | s3:unlabeled:user_mail=annotator@a.test | s4:unlabeled:user_mail=annotator@a.test | s5:unlabeled:user_mail=outsider@a.test",
    "owner/chk-many": "200 total=4 s5:None:user_mail=checker@a.test | s5:None:user_mail=chk2@a.test | s6:None:user_mail=checker@a.test | s8:None:user_mail=checker@a.test",
    "owner/chk-search": "200 total=1 s8:None:user_mail=checker@a.test",
    "owner/chk-tied": "200 total=2 s5:None:user_mail=checker@a.test | s5:None:user_mail=chk2@a.test",
    "owner/chk-unvalidated": "200 total=3 s5:None:user_mail=checker@a.test | s5:None:user_mail=chk2@a.test | s8:None:user_mail=checker@a.test",
    "owner/rev-editable": "200 total=3 s5:None:user_mail=reviewer@a.test | s6:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "owner/rev-many": "200 total=4 s5:None:user_mail=reviewer@a.test | s6:None:user_mail=reviewer@a.test | s7:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "owner/rev-not-editable": "200 total=3 s5:None:user_mail=reviewer@a.test | s6:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "owner/rev-rejected": "200 total=2 s5:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "owner/rev-search": "200 total=1 s6:None:user_mail=reviewer@a.test",
    "owner/rev-unreviewed": "200 total=2 s5:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "reviewer/ann-editable": "200 total=0 ",
    "reviewer/ann-labeled": "200 total=0 ",
    "reviewer/ann-many": "200 total=0 ",
    "reviewer/ann-not-editable": "200 total=0 ",
    "reviewer/ann-rejected": "200 total=0 ",
    "reviewer/ann-req-user": "200 total=0 ",
    "reviewer/ann-search": "200 total=0 ",
    "reviewer/ann-search-id": "200 total=0 ",
    "reviewer/ann-unlabeled": "200 total=0 ",
    "reviewer/chk-many": "200 total=0 ",
    "reviewer/chk-search": "200 total=0 ",
    "reviewer/chk-tied": "200 total=0 ",
    "reviewer/chk-unvalidated": "200 total=0 ",
    "reviewer/rev-editable": "200 total=0 ",
    "reviewer/rev-many": "200 total=4 s5:None:annotator_username=annotator,user_mail=reviewer@a.test | s6:None:annotator_username=annotator,user_mail=reviewer@a.test | s7:None:annotator_username=annotator,user_mail=reviewer@a.test | s8:None:annotator_username=annotator,user_mail=reviewer@a.test",
    "reviewer/rev-not-editable": "200 total=3 s5:None:annotator_username=annotator,user_mail=reviewer@a.test | s6:None:annotator_username=annotator,user_mail=reviewer@a.test | s8:None:annotator_username=annotator,user_mail=reviewer@a.test",
    "reviewer/rev-rejected": "200 total=2 s5:None:annotator_username=annotator,user_mail=reviewer@a.test | s8:None:annotator_username=annotator,user_mail=reviewer@a.test",
    "reviewer/rev-search": "200 total=1 s6:None:annotator_username=annotator,user_mail=reviewer@a.test",
    "reviewer/rev-unreviewed": "200 total=2 s5:None:annotator_username=annotator,user_mail=reviewer@a.test | s8:None:annotator_username=annotator,user_mail=reviewer@a.test",
    "superuser/ann-editable": "200 total=2 s5:labeled:user_mail=annotator@a.test | s6:labeled:user_mail=annotator@a.test",
    "superuser/ann-labeled": "200 total=2 s5:labeled:user_mail=annotator@a.test | s6:labeled:user_mail=annotator@a.test",
    "superuser/ann-many": "200 total=12 org A text:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=outsider@a.test | s1:unlabeled:user_mail=annotator@a.test | s2:unlabeled:user_mail=annotator@a.test | s3:unlabeled:user_mail=annotator@a.test | s4:unlabeled:user_mail=annotator@a.test | s5:labeled:user_mail=annotator@a.test | s5:unlabeled:user_mail=outsider@a.test | s6:labeled:user_mail=annotator@a.test | s7:draft:user_mail=annotator@a.test | s9:skipped:user_mail=annotator@a.test",
    "superuser/ann-not-editable": "200 total=2 s5:labeled:user_mail=annotator@a.test | s6:labeled:user_mail=annotator@a.test",
    "superuser/ann-rejected": "200 total=2 s5:labeled:user_mail=annotator@a.test | s7:draft:user_mail=annotator@a.test",
    "superuser/ann-req-user": "200 total=6 org A text:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=annotator@a.test | s1:unlabeled:user_mail=annotator@a.test | s2:unlabeled:user_mail=annotator@a.test | s3:unlabeled:user_mail=annotator@a.test | s4:unlabeled:user_mail=annotator@a.test",
    "superuser/ann-search": "200 total=1 s1:unlabeled:user_mail=annotator@a.test",
    "superuser/ann-search-id": "200 total=1 s2:unlabeled:user_mail=annotator@a.test",
    "superuser/ann-unlabeled": "200 total=8 org A text:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=annotator@a.test | s0:unlabeled:user_mail=outsider@a.test | s1:unlabeled:user_mail=annotator@a.test | s2:unlabeled:user_mail=annotator@a.test | s3:unlabeled:user_mail=annotator@a.test | s4:unlabeled:user_mail=annotator@a.test | s5:unlabeled:user_mail=outsider@a.test",
    "superuser/chk-many": "200 total=4 s5:None:user_mail=checker@a.test | s5:None:user_mail=chk2@a.test | s6:None:user_mail=checker@a.test | s8:None:user_mail=checker@a.test",
    "superuser/chk-search": "200 total=1 s8:None:user_mail=checker@a.test",
    "superuser/chk-tied": "200 total=2 s5:None:user_mail=checker@a.test | s5:None:user_mail=chk2@a.test",
    "superuser/chk-unvalidated": "200 total=3 s5:None:user_mail=checker@a.test | s5:None:user_mail=chk2@a.test | s8:None:user_mail=checker@a.test",
    "superuser/rev-editable": "200 total=3 s5:None:user_mail=reviewer@a.test | s6:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "superuser/rev-many": "200 total=4 s5:None:user_mail=reviewer@a.test | s6:None:user_mail=reviewer@a.test | s7:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "superuser/rev-not-editable": "200 total=3 s5:None:user_mail=reviewer@a.test | s6:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "superuser/rev-rejected": "200 total=2 s5:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
    "superuser/rev-search": "200 total=1 s6:None:user_mail=reviewer@a.test",
    "superuser/rev-unreviewed": "200 total=2 s5:None:user_mail=reviewer@a.test | s8:None:user_mail=reviewer@a.test",
}

# The one difference to master that is wanted. The managerial super check list had no ORDER BY, so the rows of one task
# (here s5, checked by two super checkers) came in the order the plan happened to produce (master: the order of the table
# rows, which is not the order of the ids once a row was rewritten). They come in the order of the annotation ids now,
# as in the other five lists: chk2 checked first.
ORDER_NOW_DEFINED = {
    "manager/chk-many": "200 total=4 s5:None:user_mail=chk2@a.test | s5:None:user_mail=checker@a.test | s6:None:user_mail=checker@a.test | s8:None:user_mail=checker@a.test",
    "manager/chk-tied": "200 total=2 s5:None:user_mail=chk2@a.test | s5:None:user_mail=checker@a.test",
    "manager/chk-unvalidated": "200 total=3 s5:None:user_mail=chk2@a.test | s5:None:user_mail=checker@a.test | s8:None:user_mail=checker@a.test",
    "owner/chk-many": "200 total=4 s5:None:user_mail=chk2@a.test | s5:None:user_mail=checker@a.test | s6:None:user_mail=checker@a.test | s8:None:user_mail=checker@a.test",
    "owner/chk-tied": "200 total=2 s5:None:user_mail=chk2@a.test | s5:None:user_mail=checker@a.test",
    "owner/chk-unvalidated": "200 total=3 s5:None:user_mail=chk2@a.test | s5:None:user_mail=checker@a.test | s8:None:user_mail=checker@a.test",
    "superuser/chk-many": "200 total=4 s5:None:user_mail=chk2@a.test | s5:None:user_mail=checker@a.test | s6:None:user_mail=checker@a.test | s8:None:user_mail=checker@a.test",
    "superuser/chk-tied": "200 total=2 s5:None:user_mail=chk2@a.test | s5:None:user_mail=checker@a.test",
    "superuser/chk-unvalidated": "200 total=3 s5:None:user_mail=chk2@a.test | s5:None:user_mail=checker@a.test | s8:None:user_mail=checker@a.test",
}


def stale_statistics(testcase):
    """Make Postgres believe what it believes after a vacuum that saw only rows of a transaction in progress:
    pages but no tuples, and no column statistics (the catalog rows are rolled back with the test)."""
    with connection.cursor() as cursor:
        cursor.execute("SHOW is_superuser")
        if cursor.fetchone()[0] != "on":
            testcase.skipTest("the catalog can only be changed by a superuser (the test stack's user is one)")
        cursor.execute("UPDATE pg_class SET reltuples = 0, relpages = 5 WHERE relname IN ('tasks_task', 'tasks_annotation')")
        cursor.execute(
            "DELETE FROM pg_statistic WHERE starelid IN ('tasks_task'::regclass, 'tasks_annotation'::regclass)"
        )


class ListWithoutStatistics(TenantTestCase):
    COUNT = 300

    def setUp(self):
        super().setUp()
        tasks = Task.objects.bulk_create(
            [Task(project_id=self.project_a, data={"text": f"t{i}"}, task_status="incomplete") for i in range(self.COUNT)]
        )
        Annotation.objects.bulk_create(
            [Annotation(task=t, result=[], completed_by=self.annotator, annotation_status="unlabeled") for t in tasks]
        )
        stale_statistics(self)
        with connection.cursor() as cursor:
            # the broken plan did not finish (minutes); a bound makes the test fail instead of stall
            cursor.execute("SET LOCAL statement_timeout = 10000")

    def list(self, user):
        r = self.client_for(user).get(
            f"/task/?project_id={self.project_a.id}&annotation_status=['unlabeled']&page=1&records=10"
        )
        self.assertEqual(r.status_code, 200, r.content[:200])
        return r.json()

    def test_the_annotators_list_does_not_run_away(self):
        body = self.list(self.annotator)
        self.assertEqual(body["total_count"], self.COUNT + 1)
        self.assertEqual(len(body["result"]), 10)

    def test_the_managers_list_does_not_run_away(self):
        body = self.list(self.manager)
        self.assertEqual(body["total_count"], self.COUNT + 1)


class ListResultsUnchanged(TenantTestCase):
    """The rows every role gets from the lists, recorded on master before the queries were rewritten (GOLDEN) and
    compared now: the rewrite changes how the rows are found, never which rows, never for whom."""

    def setUp(self):
        super().setUp()
        Project.objects.filter(pk=self.project_a.pk).update(project_stage=3)
        self.chk2 = self.make_user("chk2@a.test", User.SUPER_CHECKER)
        self.project_a.annotators.add(self.chk2)
        self.project_a.annotation_reviewers.add(self.chk2)
        self.project_a.review_supercheckers.add(self.chk2)
        names = [f"s{i}" for i in range(12)]
        tasks = Task.objects.bulk_create(
            [Task(project_id=self.project_a, data={"text": n}, task_status="incomplete") for n in names]
        )
        self.tasks = dict(zip(names, tasks))
        # annotator annotations: 0-4 unlabeled, 5 labeled, 6 labeled, 7 draft, 8 to_be_revised, 9 skipped
        states = ["unlabeled"] * 5 + ["labeled", "labeled", "draft", "to_be_revised", "skipped"]
        self.annotations = {}
        for n, state in zip(names, states):
            self.annotations[n] = Annotation.objects.create(
                task=self.tasks[n], result=[], completed_by=self.annotator, annotation_status=state
            )
        # a second annotator works on two of the same tasks
        for n in ("s0", "s5"):
            Annotation.objects.create(task=self.tasks[n], result=[], completed_by=self.outsider, annotation_status="unlabeled")
        # the two counters are told apart: ``rejected`` of the annotation lists reads ``review_count``, ``rejected`` of
        # the review list reads ``super_check_count`` (s5 has both, s7 only the first, s8 only the second)
        for n, counters in (
            ("s5", {"review_count": 1, "super_check_count": 1}),
            ("s7", {"review_count": 1, "super_check_count": 0}),
            ("s8", {"review_count": 0, "super_check_count": 1}),
        ):
            Task.objects.filter(pk=self.tasks[n].pk).update(revision_loop_count=counters)
        # the review and super check chains of the labeled tasks
        self.reviews = {}
        for n, state in (("s5", "unreviewed"), ("s6", "accepted"), ("s7", "to_be_revised"), ("s8", "unreviewed")):
            self.reviews[n] = Annotation.objects.create(
                task=self.tasks[n], result=[], completed_by=self.reviewer, annotation_type=2,
                annotation_status=state, parent_annotation=self.annotations[n],
            )
        # a second super checker has checked s5 too: two super check annotations on ONE task. The one of chk2 is the
        # first (the lower id) and is then updated, which moves its row to the end of the table: the heap order of
        # the two rows is the opposite of the id order, so a list without ``ORDER BY id`` shows it
        self.chk2_annotation = Annotation.objects.create(
            task=self.tasks["s5"], result=[], completed_by=self.chk2, annotation_type=3,
            annotation_status="unvalidated", parent_annotation=self.reviews["s5"],
        )
        for n, state in (("s5", "unvalidated"), ("s6", "validated"), ("s8", "unvalidated")):
            Annotation.objects.create(
                task=self.tasks[n], result=[], completed_by=self.checker, annotation_type=3,
                annotation_status=state, parent_annotation=self.reviews[n],
            )
        Annotation.objects.filter(pk=self.chk2_annotation.pk).update(supercheck_notes="looked at it again")
        # another project's annotation must never show
        Annotation.objects.filter(pk=self.annotation_b.pk).update(annotation_status="unlabeled")

    def queries(self):
        a = self.annotator.id
        return {
            "ann-unlabeled": "annotation_status=['unlabeled']",
            "ann-labeled": "annotation_status=['labeled']",
            "ann-many": "annotation_status=['unlabeled','labeled','draft','skipped']",
            "ann-rejected": "annotation_status=['labeled','draft','to_be_revised']&rejected=True",
            "ann-search": "annotation_status=['unlabeled']&search_text=s1",
            "ann-search-id": f"annotation_status=['unlabeled']&search_id={self.tasks['s2'].id}",
            "ann-editable": "annotation_status=['labeled']&editable=true",
            "ann-not-editable": "annotation_status=['labeled']&editable=false",
            "ann-req-user": f"annotation_status=['unlabeled']&req_user={a}",
            "rev-unreviewed": "review_status=['unreviewed']",
            "rev-many": "review_status=['unreviewed','accepted','to_be_revised']",
            "rev-rejected": "review_status=['unreviewed','to_be_revised']&rejected=True",
            "rev-search": "review_status=['unreviewed','accepted']&search_text=s6",
            "rev-editable": "review_status=['unreviewed','accepted']&editable=true",
            "rev-not-editable": "review_status=['unreviewed','accepted']&editable=false",
            "chk-unvalidated": "supercheck_status=['unvalidated']",
            "chk-many": "supercheck_status=['unvalidated','validated']",
            "chk-search": "supercheck_status=['unvalidated','validated']&search_text=s8",
            "chk-tied": "supercheck_status=['unvalidated','validated']&search_text=s5",
        }

    def users(self):
        return {
            "annotator": self.annotator, "reviewer": self.reviewer, "checker": self.checker,
            "chk2": self.chk2, "manager": self.manager, "owner": self.owner, "superuser": self.superuser,
            "outsider": self.outsider, "other_owner": self.other_owner,
        }

    @staticmethod
    def signature(response):
        if response.status_code != 200:
            return str(response.status_code)
        body = response.json()
        rows = []
        for row in body["result"]:
            who = ",".join(f"{k}={row[k]}" for k in sorted(row) if k.endswith(("_mail", "_username")))
            rows.append(f"{row['data'].get('text')}:{row.get('annotation_status')}:{who}")
        return f"200 total={body['total_count']} " + " | ".join(rows)

    def snapshot(self):
        out = {}
        for uname, user in self.users().items():
            client = self.client_for(user)
            for qname, query in self.queries().items():
                r = client.get(f"/task/?project_id={self.project_a.id}&{query}&page=1&records=50")
                out[f"{uname}/{qname}"] = self.signature(r)
        return out

    def test_every_role_gets_the_rows_it_got_before(self):
        snapshot = self.snapshot()
        if os.environ.get("RECORD_GOLDEN"):
            print("GOLDEN-BEGIN\n" + json.dumps(snapshot, indent=1, sort_keys=True) + "\nGOLDEN-END")
            return
        expected = {**GOLDEN, **ORDER_NOW_DEFINED}
        self.assertEqual(sorted(snapshot), sorted(expected))
        for key in sorted(expected):
            self.assertEqual(snapshot[key], expected[key], key)

    def test_the_defined_order_is_the_only_difference_to_master(self):
        for key, now in ORDER_NOW_DEFINED.items():
            was = GOLDEN[key]
            self.assertNotEqual(was, now, key)
            self.assertEqual(sorted(was.split(" ", 2)[2].split(" | ")), sorted(now.split(" ", 2)[2].split(" | ")), key)
            self.assertEqual(was.split(" ", 2)[:2], now.split(" ", 2)[:2], key)

    def test_the_fixture_is_not_empty(self):
        # a golden of empty lists would prove nothing
        snapshot = self.snapshot()
        filled = [k for k, v in snapshot.items() if v.startswith("200") and "total=0" not in v]
        self.assertGreater(len(filled), 30)
        for role in ("annotator", "reviewer", "checker", "manager", "owner", "superuser"):
            self.assertTrue(any(k.startswith(role + "/") for k in filled), role)

    def test_rows_of_one_task_come_in_annotation_id_order(self):
        """Two super checkers checked s5. The managerial list answers one row per annotation and, for the same task,
        in the order of the annotation ids (it had no ORDER BY: the order of such tied rows was whatever the plan
        gave). chk2 checked first, so chk2 comes first, although its row was rewritten and now lies after the other."""
        self.assertLess(self.chk2_annotation.id, Annotation.objects.get(task=self.tasks["s5"], completed_by=self.checker, annotation_type=3).id)
        for user in (self.manager, self.owner, self.superuser):
            r = self.client_for(user).get(
                f"/task/?project_id={self.project_a.id}&supercheck_status=['unvalidated','validated']&search_text=s5&page=1&records=50"
            )
            self.assertEqual(r.status_code, 200)
            mails = [row["user_mail"] for row in r.json()["result"]]
            self.assertEqual(mails, ["chk2@a.test", "checker@a.test"], user.email)
