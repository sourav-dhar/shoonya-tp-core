from django.test import SimpleTestCase


class CiGateProofTest(SimpleTestCase):
    """DELIBERATELY FAILING (card P1-0): proves that the `backend-tests` job turns red on a failing test.
    The next commit deletes this file."""

    def test_the_gate_turns_red(self):
        assert False, "deliberate failure: the backend-tests job must be red on this commit"
