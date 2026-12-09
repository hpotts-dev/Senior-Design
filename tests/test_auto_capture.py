import unittest

from beamdiag.auto_capture import AutoCaptureTrigger


class AutoCaptureTests(unittest.TestCase):
    def test_one_absent_frame_restarts_the_sixty_second_window(self):
        trigger = AutoCaptureTrigger()
        ns = 1_000_000_000
        trigger.arm(0)
        for second in range(91):
            trigger.observe(second*ns, second != 30, fps=1)
        self.assertIsNone(trigger.evaluate(90*ns, capturing=False)[0])
        trigger.observe(91*ns, True, fps=1)
        self.assertIs(trigger.evaluate(91*ns, capturing=False)[0], True)

    def test_camera_gap_breaks_the_absence_window_and_cannot_stop_capture(self):
        trigger = AutoCaptureTrigger()
        ns = 1_000_000_000
        trigger.arm(0)
        for second in range(100):
            trigger.observe(second*ns, False, fps=1)
        self.assertEqual(trigger.evaluate(500*ns, capturing=True), (None, "Waiting for Near Field frames"))
        for second in range(500, 680):
            trigger.observe(second*ns, False, fps=1)
        self.assertIsNone(trigger.evaluate(679*ns, capturing=True)[0])
        trigger.observe(680*ns, False, fps=1)
        self.assertIs(trigger.evaluate(680*ns, capturing=True)[0], False)
