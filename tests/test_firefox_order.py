import unittest
from unittest import mock

import main


class FirefoxOrderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        main.tasks_status.clear()

    def test_order_defaults_to_firefox(self):
        request = main.OrderRequest(url="https://example.com/item", task="buy it")
        self.assertEqual(request.browser, "firefox")
        self.assertEqual(request.model, main.firefox_agent.DEFAULT_MODEL)

    def test_chrome_is_still_selectable(self):
        request = main.OrderRequest(url="https://example.com/item", task="buy it", browser="chrome")
        self.assertEqual(request.browser, "chrome")

    async def test_done_marks_task_completed(self):
        task_id = "t-done"
        main.tasks_status[task_id] = {"id": task_id, "status": main.TaskStatus.QUEUED}

        async def fake_run(url, task, **kwargs):
            return {"status": "done", "message": "order 123", "steps": []}

        with mock.patch.object(main.firefox_agent, "run_task", fake_run):
            await main.perform_firefox_order(
                task_id, main.OrderRequest(url="https://example.com/item", task="buy it")
            )

        self.assertEqual(main.tasks_status[task_id]["status"], main.TaskStatus.COMPLETED)
        self.assertEqual(main.tasks_status[task_id]["result"]["message"], "order 123")
        self.assertIn("completed_at", main.tasks_status[task_id])

    async def test_stop_marks_task_failed_with_reason(self):
        task_id = "t-stop"
        main.tasks_status[task_id] = {"id": task_id, "status": main.TaskStatus.QUEUED}

        async def fake_run(url, task, **kwargs):
            return {"status": "stopped", "message": "needs CVV", "steps": []}

        with mock.patch.object(main.firefox_agent, "run_task", fake_run):
            await main.perform_firefox_order(
                task_id, main.OrderRequest(url="https://example.com/item", task="buy it")
            )

        self.assertEqual(main.tasks_status[task_id]["status"], main.TaskStatus.FAILED)
        self.assertEqual(main.tasks_status[task_id]["error"], "needs CVV")

    async def test_exception_marks_task_failed(self):
        task_id = "t-error"
        main.tasks_status[task_id] = {"id": task_id, "status": main.TaskStatus.QUEUED}

        async def fake_run(url, task, **kwargs):
            raise RuntimeError("firefox did not start")

        with mock.patch.object(main.firefox_agent, "run_task", fake_run):
            await main.perform_firefox_order(
                task_id, main.OrderRequest(url="https://example.com/item", task="buy it")
            )

        self.assertEqual(main.tasks_status[task_id]["status"], main.TaskStatus.FAILED)
        self.assertIn("firefox did not start", main.tasks_status[task_id]["error"])

    async def test_firefox_headless_can_be_disabled(self):
        task_id = "t-headful"
        main.tasks_status[task_id] = {"id": task_id, "status": main.TaskStatus.QUEUED}
        seen = {}

        async def fake_run(url, task, **kwargs):
            seen.update(kwargs)
            return {"status": "done", "message": "ok", "steps": []}

        with mock.patch.object(main.firefox_agent, "run_task", fake_run), mock.patch.dict(
            "os.environ", {"FIREFOX_HEADLESS": "0"}
        ):
            await main.perform_firefox_order(
                task_id, main.OrderRequest(url="https://example.com/item", task="buy it")
            )

        self.assertFalse(seen["headless"])

    async def test_record_dir_is_forwarded(self):
        task_id = "t-record"
        main.tasks_status[task_id] = {"id": task_id, "status": main.TaskStatus.QUEUED}
        seen = {}

        async def fake_run(url, task, **kwargs):
            seen.update(kwargs)
            return {"status": "done", "message": "ok", "steps": []}

        with mock.patch.object(main.firefox_agent, "run_task", fake_run), mock.patch.dict(
            "os.environ", {"FIREFOX_RECORD_DIR": "/tmp/bp-videos"}
        ):
            await main.perform_firefox_order(
                task_id, main.OrderRequest(url="https://example.com/item", task="buy it")
            )

        self.assertEqual(str(seen["record"]), "/tmp/bp-videos/t-record.mp4")


if __name__ == "__main__":
    unittest.main()
