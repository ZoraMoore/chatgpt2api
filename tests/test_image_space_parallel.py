from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path
from threading import Event, Lock

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-admin-key")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.image_space_service import DELETE_PATH, ImageSpaceError, ImageSpaceService, account_ref


def image(account_index, image_index):
    key = f"account-{account_index}-image-{image_index}"
    return {"library_file_id": key, "file_id": "file-" + key,
            "parent_directory_id": "", "file_name": key + ".png"}


class AccountPool:
    def __init__(self, count):
        self.rows = [{"access_token": f"parallel-test-token-{index}",
                      "management_id": f"{index + 1:064x}",
                      "email": f"account-{index}@example.test", "source_type": "web"}
                     for index in range(count)]

    def list_accounts(self):
        return list(self.rows)

    def get_account(self, token):
        return next((account for account in self.rows if account["access_token"] == token), None)


class ParallelImageSpaceTests(unittest.TestCase):
    def setUp(self):
        self.services = []
        self.gates = []

    def tearDown(self):
        # 断言失败也释放假上游，避免后台线程污染后续用例。
        for gate in self.gates:
            gate.set()
        for service in self.services:
            self.wait_done(service)

    def gate(self):
        gate = Event()
        self.gates.append(gate)
        return gate

    def service(self, accounts, factory, **kwargs):
        service = ImageSpaceService(accounts, factory, **kwargs)
        self.services.append(service)
        return service

    def wait_done(self, service):
        deadline = time.monotonic() + 20
        tick = Event()
        while service.active and time.monotonic() < deadline:
            tick.wait(.001)
        self.assertFalse(service.active, "所有账号完成后必须释放任务占用")

    def assert_busy(self, service, job_id, accounts):
        with self.assertRaises(ImageSpaceError):
            service.preview([account_ref(accounts.rows[0])])
        with self.assertRaises(ImageSpaceError):
            service.execute(job_id)

    def test_worker_count_accepts_only_integers_between_one_and_five(self):
        accounts = AccountPool(1)
        for value in (1, 3, 5):
            with self.subTest(valid=value):
                self.service(accounts, lambda account: None, account_workers=value)
        for value in (True, False, 0, -1, 6, 100, 3.0, "3", None):
            with self.subTest(invalid=value), self.assertRaises(ValueError):
                ImageSpaceService(accounts, lambda account: None, account_workers=value)

    def test_default_preview_overlaps_three_accounts_and_queues_seven(self):
        accounts = AccountPool(7)
        release = self.gate()
        release_last = self.gate()
        first_three_started = Event()
        final_started = Event()
        lock = Lock()
        started = []
        active = set()
        maximum = 0
        created = []
        closed = []

        class Client:
            def __init__(client, account):
                client.index = accounts.rows.index(account)
                created.append(client)

            def scan(client, progress=lambda count: None):
                nonlocal maximum
                index = client.index
                with lock:
                    started.append(index)
                    active.add(index)
                    maximum = max(maximum, len(active))
                    if len(started) == 3:
                        first_three_started.set()
                    if index == 6:
                        final_started.set()
                progress(index + 1)
                if not release.wait(15):
                    raise RuntimeError("测试未释放预览屏障")
                if index == 6 and not release_last.wait(15):
                    raise RuntimeError("测试未释放最后一个账号")
                return {entry["library_file_id"]: entry for entry in
                        (image(index, number) for number in range(index + 1))}

            def close(client):
                with lock:
                    active.remove(client.index)
                    closed.append(client.index)
                if client.index == 0:
                    raise RuntimeError("关闭连接异常不能中断其余账号")

        service = self.service(accounts, Client)
        job_id = service.preview([], all_accounts=True)
        self.assertTrue(first_three_started.wait(5), "默认应有 3 个账号同时扫描")
        with lock:
            self.assertEqual(3, len(started))
            self.assertEqual(3, maximum)
        self.assert_busy(service, job_id, accounts)
        release.set()
        self.assertTrue(final_started.wait(5), "排队中的第 7 个账号应继续处理")
        self.assertTrue(service.active)
        self.assert_busy(service, job_id, accounts)
        release_last.set()
        self.wait_done(service)

        job = service.get(job_id)
        self.assertEqual("ready", job["status"])
        self.assertEqual([index + 1 for index in range(7)], [row["total"] for row in job["accounts"]])
        self.assertTrue(all(row["phase"] == "ready" for row in job["accounts"]))
        self.assertEqual(3, maximum)
        self.assertEqual(list(range(7)), sorted(started))
        self.assertEqual(list(range(7)), sorted(closed))
        self.assertEqual(7, len({id(client) for client in created}))

    def test_configured_preview_limit_is_honored(self):
        for workers in (1, 5):
            with self.subTest(workers=workers):
                accounts = AccountPool(7)
                release = self.gate()
                filled = Event()
                lock = Lock()
                active = 0
                maximum = 0
                started = 0

                class Client:
                    def __init__(client, account):
                        pass

                    def scan(client, progress=lambda count: None):
                        nonlocal active, maximum, started
                        with lock:
                            active += 1
                            started += 1
                            maximum = max(maximum, active)
                            if active == workers:
                                filled.set()
                        if not release.wait(15):
                            raise RuntimeError("测试未释放预览屏障")
                        return {}

                    def close(client):
                        nonlocal active
                        with lock:
                            active -= 1

                service = self.service(accounts, Client, account_workers=workers)
                job_id = service.preview([], all_accounts=True)
                self.assertTrue(filled.wait(5))
                with lock:
                    self.assertEqual(workers, started)
                    self.assertEqual(workers, maximum)
                release.set()
                self.wait_done(service)
                self.assertEqual(7, started)
                self.assertEqual(workers, maximum)
                self.assertEqual("ready", service.get(job_id)["status"])

    def test_execute_preserves_account_rows_batches_and_busy_state_after_failures(self):
        accounts = AccountPool(7)
        release_first = self.gate()
        release_other = self.gate()
        fourth_started = Event()
        all_other_closed = Event()
        lock = Lock()
        created = {index: [] for index in range(7)}
        batches = {index: [] for index in range(7)}
        operations = {index: [] for index in range(7)}
        executing = set()
        started = []
        closed = set()
        maximum = 0
        image_counts = [51, 1, 2, 3, 4, 5, 6]

        class Client:
            def __init__(client, account):
                nonlocal maximum
                client.index = accounts.rows.index(account)
                client.operation_lock = Lock()
                with lock:
                    client.preview = not created[client.index]
                    created[client.index].append(client)
                    if not client.preview:
                        executing.add(client.index)
                        started.append(client.index)
                        maximum = max(maximum, len(executing))
                        if len(started) >= 4:
                            fourth_started.set()

            def scan(client, progress=lambda count: None):
                index = client.index
                if not client.operation_lock.acquire(blocking=False):
                    raise AssertionError("单账号上游操作发生重叠")
                try:
                    if client.preview:
                        if index == 1:
                            raise RuntimeError("parallel-test-token-1 proxy-password")
                        progress(image_counts[index])
                        return {entry["library_file_id"]: entry for entry in
                                (image(index, number) for number in range(image_counts[index]))}
                    operations[index].append("scan")
                    # 任务中新图片不属于确认快照，不能加入删除批次。
                    new = image(index, "new")
                    return {new["library_file_id"]: new}
                finally:
                    client.operation_lock.release()

            def post(client, path, body):
                index = client.index
                if not client.operation_lock.acquire(blocking=False):
                    raise AssertionError("单账号删除批次发生重叠")
                try:
                    if path != DELETE_PATH:
                        raise AssertionError("仅允许调用图片批量删除接口")
                    files = body["files"]
                    expected = [image(index, number) for number in
                                range(sum(len(batch) for batch in batches[index]),
                                      sum(len(batch) for batch in batches[index]) + len(files))]
                    if files != expected:
                        raise AssertionError("账号快照串号或批次顺序错误")
                    batches[index].append(files)
                    operations[index].append("post")
                    if index == 0 and not release_first.wait(15):
                        raise RuntimeError("测试未释放首账号")
                    if index == 2 and not release_other.wait(15):
                        raise RuntimeError("测试未释放另一账号")
                    if index == 3:
                        raise RuntimeError("parallel-test-token-3 proxy-password")
                    return {"success": True}
                finally:
                    client.operation_lock.release()

            def close(client):
                if client.preview:
                    return
                with lock:
                    executing.remove(client.index)
                    closed.add(client.index)
                    if closed == {2, 3, 4, 5, 6}:
                        all_other_closed.set()
                if client.index in (2, 3):
                    raise RuntimeError("关闭连接失败")

        service = self.service(accounts, Client)
        job_id = service.preview([], all_accounts=True)
        self.wait_done(service)
        preview = service.get(job_id)
        self.assertEqual("ready", preview["status"])
        self.assertEqual("failed", preview["accounts"][1]["phase"])
        self.assertNotIn("parallel-test-token", str(preview))

        service.execute(job_id)
        self.assertTrue(fourth_started.wait(5), "账号快速失败后必须立即处理后续排队账号")
        with lock:
            self.assertEqual(3, maximum)
            self.assertNotIn(1, started, "预览失败的账号不能执行删除")
        self.assertEqual("failed", service.get(job_id)["accounts"][3]["phase"])
        self.assert_busy(service, job_id, accounts)
        release_other.set()
        self.assertTrue(all_other_closed.wait(12), "首账号阻塞时其他账号应独立完成")
        self.assertTrue(service.active, "最后一个账号结束前不能释放全局任务占用")
        self.assertEqual("running", service.get(job_id)["status"])
        self.assert_busy(service, job_id, accounts)
        release_first.set()
        self.wait_done(service)

        job = service.get(job_id)
        self.assertEqual("partial", job["status"])
        self.assertNotIn("parallel-test-token", str(job))
        self.assertNotIn("proxy-password", str(job))
        self.assertEqual(["completed", "failed", "completed", "failed", "completed", "completed", "completed"],
                         [row["phase"] for row in job["accounts"]])
        self.assertEqual([25, 25, 1], [len(batch) for batch in batches[0]])
        self.assertEqual(["post", "post", "post", "scan"], operations[0])
        self.assertEqual([], batches[1])
        self.assertEqual(3, maximum)
        for index in (0, 2, 4, 5, 6):
            with self.subTest(account=index):
                row = job["accounts"][index]
                self.assertEqual(image_counts[index], row["total"])
                self.assertEqual(image_counts[index], row["attempted"])
                self.assertEqual(image_counts[index], row["accepted"])
                self.assertEqual(image_counts[index], row["verified"])
                self.assertEqual(0, row["remaining"])
                self.assertEqual(2, len(created[index]))
                self.assertIsNot(created[index][0], created[index][1])


if __name__ == "__main__":
    unittest.main()
