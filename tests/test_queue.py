import sys
import tempfile
import time
import unittest
import weakref
from pathlib import Path
from threading import Event, Thread, current_thread
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from forge_generation_queue.queue import GalleryPreview, GenerationQueue


def until(predicate, seconds=3):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.005)
    raise AssertionError("timed out")


class QueueTests(unittest.TestCase):
    def test_overwritten_gallery_file_cannot_change_delivered_or_retried_results(self):
        class Image:
            def __init__(self, color):
                self.color = color

            def copy(self):
                return Image(self.color)

        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            output = directory / "sample"
            saves = []

            def save(image):
                self.assertFalse(hasattr(image, "already_saved_as"))
                path = directory / str(len(saves))
                path.write_text(image.color)
                saves.append(path)
                return str(path)

            def execute(job, engine):
                image = Image(job.args[0])
                output.write_text(image.color)
                image.already_saved_as = str(output)
                return ({"value": [(GalleryPreview(image, save), job.owner)]}, job.args[0])

            q = self.make(execute)
            a = q.enqueue("a", "tab A", ["red"], None)
            until(lambda: a.state == "done")
            self.assertEqual(saves, [])
            _, first = q.snapshot(a.owner)
            path = Path(first[0]["value"][0][0].already_saved_as)
            b = q.enqueue("b", "tab B", ["blue"], None)
            until(lambda: b.state == "done")
            for job, color in ((b, "blue"), (a, "red"), (b, "blue")):
                _, result = q.snapshot(job.owner)
                image, caption = result[0]["value"][0]
                self.assertEqual((Path(image.already_saved_as).read_text(), caption, result[1]), (color, job.owner, color))
            self.assertEqual((path.read_text(), output.read_text()), ("red", "blue"))
            self.assertEqual(len(saves), 2)

    def test_redelivery_copies_containers_and_releases_image_after_ack(self):
        class Image:
            already_saved_as = "generated.webp"

        refs = []
        def execute(job, queue):
            image = Image()
            refs.append(weakref.ref(image))
            return ({"value": [(image, "caption")]},)

        queue = self.make(execute)
        job = queue.enqueue("image", "tab", [], None)
        until(lambda: job.state == "done")
        state, first = queue.snapshot("tab")
        self.assertIs(first[0]["value"][0][0], refs[0]())
        first[0]["value"].clear()
        self.assertEqual(queue.snapshot("tab")[1][0]["value"], [(refs[0](), "caption")])
        queue.snapshot("tab", state["result_seq"])
        until(lambda: refs[0]() is None)

    def test_abandoned_results_expire_without_another_request(self):
        class Image:
            pass

        refs = []
        def execute(job, queue):
            image = Image()
            refs.append(weakref.ref(image))
            return [image]

        queue = self.make(execute)
        with patch("forge_generation_queue.queue.RESULT_TTL", 0.1):
            job = queue.enqueue("abandoned", "tab", [], None)
            until(lambda: job.state == "done")
            until(lambda: refs[0]() is None)
            self.assertFalse(queue.latest)

    def make(self, execute, interrupt=lambda job: None, limit=32):
        queue = GenerationQueue(execute, interrupt, limit)
        self.addCleanup(queue.close)
        return queue

    def test_fifo_snapshot_duplicate_and_delete_pending(self):
        gate = Event()
        seen = []

        def execute(job, queue):
            if not queue.claim(job, lambda: None):
                return
            gate.wait(2)
            seen.append(job.args)
            return ({"value": job.args[0]},)

        q = self.make(execute)
        source = ["A", [1]]
        q.enqueue("a", (None, "owner"), source, None)
        until(lambda: q.jobs["a"].state == "running")
        source[1][0] = 99
        q.enqueue("a", (None, "owner"), ["duplicate"], None)
        q.enqueue("b", (None, "owner"), ["B"], None)
        q.enqueue("c", (None, "owner"), ["C"], None)
        self.assertFalse(q.cancel((None, "other"), "b"))
        self.assertTrue(q.cancel((None, "owner"), "b"))
        gate.set()
        until(lambda: not q.has_work())
        self.assertEqual(seen, [("A", [1]), ("C",)])
        self.assertEqual(q.jobs["b"].state, "cancelled")
        snapshot, result = q.snapshot((None, "owner"))
        result[0]["value"] = "mutated"
        self.assertEqual(q.snapshot((None, "owner"))[1][0]["value"], "C")
        self.assertIsNone(q.snapshot((None, "owner"), snapshot["result_seq"])[1])

    def test_completion_wakes_result_waits_in_reservation_order(self):
        owner = (None, "owner")
        gates = {name: Event() for name in "ABC"}
        for gate in gates.values():
            self.addCleanup(gate.set)

        def execute(job, queue):
            if queue.claim(job, lambda: None):
                gates[job.id].wait(4)
                return (job.args[0],)

        q = self.make(execute)
        for name in gates:
            q.enqueue(name, owner, [name], None)

        acknowledged = 0
        for name in gates:
            until(lambda: q.jobs[name].state == "running")
            waiting = Event()
            received = []
            reader = Thread(target=lambda: received.append(q.snapshot(owner, acknowledged, wait_for=name)),
                            daemon=True)
            original_wait = q.cv.wait

            def wait(timeout=None):
                if current_thread() is reader:
                    waiting.set()
                    # Make this check depend on the notification, not expiration.
                    return original_wait(5)
                return original_wait(timeout)

            with patch.object(q.cv, "wait", side_effect=wait):
                reader.start()
                try:
                    self.assertTrue(waiting.wait(2), "No result wait was entered")
                finally:
                    gates[name].set()
                    reader.join(2)
                self.assertFalse(reader.is_alive(), "Completion did not wake the waiting result request")
            state, result = received[0]
            self.assertEqual(result, (name,))
            self.assertGreater(state["result_seq"], acknowledged)
            acknowledged = state["result_seq"]
        self.assertFalse(q.has_work())

    def test_cancel_during_lock_wait_never_starts(self):
        gate = Event()
        started = []

        def execute(job, queue):
            gate.wait(2)
            queue.claim(job, lambda: started.append(job.id))

        q = self.make(execute)
        q.enqueue("a", (None, "owner"), ["A"], None)
        until(lambda: q.jobs["a"].state == "waiting")
        q.cancel((None, "owner"), "a")
        gate.set()
        time.sleep(.03)
        self.assertEqual(started, [])

    def test_cancel_running_interrupts_once_then_next(self):
        stopped = Event()
        interrupted = []

        def execute(job, queue):
            queue.claim(job, lambda: None)
            if job.id == "a":
                stopped.wait(2)

        def interrupt(job):
            interrupted.append(job.id)

        q = self.make(execute, interrupt)
        q.enqueue("a", (None, "owner"), ["A"], None)
        q.enqueue("b", (None, "owner"), ["B"], None)
        until(lambda: q.jobs["a"].state == "running")
        q.cancel((None, "owner"), "a")
        q.cancel((None, "owner"), "a")
        stopped.set()
        until(lambda: q.jobs["b"].state == "done")
        self.assertEqual(interrupted, ["a"])
        self.assertEqual(q.jobs["a"].state, "cancelled")

    def test_failed_jobs_do_not_stop_fifo_or_replay(self):
        gate = Event()
        self.addCleanup(gate.set)
        attempts = []

        def execute(job, queue):
            queue.claim(job, lambda: None)
            gate.wait(2)
            attempts.append(job.id)
            if job.id in {"a", "b"}:
                raise RuntimeError(f"{job.id} failed")
            return ({"value": job.id},)

        q = self.make(execute)
        q.enqueue("a", "owner", ["A"], None)
        q.enqueue("b", "owner", ["B"], None)
        q.enqueue("c", "other", ["C"], None)
        q.enqueue("d", "owner", ["D"], None)
        gate.set()
        until(lambda: not q.has_work())
        self.assertEqual(attempts, ["a", "b", "c", "d"])
        self.assertEqual([q.jobs[job_id].state for job_id in attempts],
                         ["failed", "failed", "done", "done"])
        state, result = q.snapshot("owner")
        self.assertEqual([row["error"] for row in state["rows"] if row["error"]],
                         ["a failed", "b failed"])
        self.assertEqual(result, ({"value": "d"},))
        self.assertEqual(q.snapshot("other")[1], ({"value": "c"},))

    def test_limit_close_and_owner_isolation(self):
        gate = Event()

        def execute(job, queue):
            queue.claim(job, lambda: None)
            gate.wait(2)

        q = self.make(execute, limit=2)
        q.enqueue("a", (None, "owner"), ["private"], None)
        q.enqueue("b", (None, "owner"), ["B"], None)
        with self.assertRaises(ValueError):
            q.enqueue("c", (None, "owner"), ["C"], None)
        self.assertEqual(q.snapshot((None, "other"))[0]["rows"], [])
        q.close()
        gate.set()
        q.worker.join(2)
        self.assertFalse(q.worker.is_alive())
        with self.assertRaises(ValueError):
            q.enqueue("d", (None, "owner"), ["D"], None)

    def test_error_from_interrupted_job_does_not_block_following_reservation(self):
        stopped = Event()
        self.addCleanup(stopped.set)

        def execute(job, queue):
            queue.claim(job, lambda: None)
            if job.id == "a":
                stopped.wait(2)
                raise RuntimeError("Interrupted")

        q = self.make(execute, interrupt=lambda job: stopped.set())
        first = q.enqueue("a", "owner", ["A"], None)
        second = q.enqueue("b", "owner", ["B"], None)
        until(lambda: first.state == "running")
        self.assertTrue(q.cancel("owner", "a"))
        until(lambda: second.state == "done")
        self.assertEqual(first.state, "cancelled")
        self.assertEqual(first.error, "")

    def test_five_clients_keep_results_until_acknowledged(self):
        def execute(job, queue):
            queue.claim(job, lambda: None)
            return ({"value": job.owner},)

        q = self.make(execute)
        for owner in range(5):
            q.enqueue(str(owner), owner, [owner], None)
        until(lambda: not q.has_work())
        for owner in range(5):
            state, result = q.snapshot(owner)
            self.assertEqual(result, ({"value": owner},))
            self.assertEqual(q.snapshot(owner)[1], result)  # Lost poll response: redeliver.
            self.assertIsNone(q.snapshot(owner, state["result_seq"])[1])
            self.assertNotIn(owner, q.latest)

    def test_result_capacity_reserves_active_clients_and_ack_frees_space(self):
        gate = Event()
        self.addCleanup(gate.set)

        def execute(job, queue):
            queue.claim(job, lambda: None)
            gate.wait(2)
            return (job.owner,)

        q = self.make(execute, limit=2)
        q.enqueue("a", "A", ["A"], None)
        gate.set()
        until(lambda: not q.has_work())
        state, _ = q.snapshot("A")
        gate.clear()
        q.enqueue("b", "B", ["B"], None)
        until(lambda: q.jobs["b"].state == "running")
        with self.assertRaisesRegex(ValueError, "pending results"):
            q.enqueue("c", "C", ["C"], None)
        q.snapshot("B", state["result_seq"])  # B cannot release A's delivery slot.
        self.assertIn("A", q.latest)
        q.snapshot("A", state["result_seq"])
        q.enqueue("c", "C", ["C"], None)
        gate.set()
        until(lambda: not q.has_work())
        self.assertEqual(q.snapshot("B")[1], ("B",))
        self.assertEqual(q.snapshot("C")[1], ("C",))

    def test_result_expiry_releases_abandoned_client_capacity(self):
        def execute(job, queue):
            queue.claim(job, lambda: None)
            return (job.owner,)

        q = self.make(execute, limit=1)
        with patch("forge_generation_queue.queue.monotonic", return_value=100):
            q.enqueue("a", "A", ["A"], None)
            until(lambda: not q.has_work())
        with patch("forge_generation_queue.queue.monotonic", return_value=1901):
            q.enqueue("b", "B", ["B"], None)
            until(lambda: not q.has_work())
            self.assertIsNone(q.snapshot("A")[1])
            self.assertEqual(q.snapshot("B")[1], ("B",))

    def test_old_ack_never_discards_newer_result_from_same_client(self):
        def execute(job, queue):
            queue.claim(job, lambda: None)
            return (job.id,)

        q = self.make(execute)
        q.enqueue("a", "A", ["A"], None)
        until(lambda: not q.has_work())
        first, _ = q.snapshot("A")
        q.enqueue("b", "A", ["B"], None)
        until(lambda: not q.has_work())
        self.assertEqual(q.snapshot("A", first["result_seq"])[1], ("b",))

    def completion_boundary(self, queue, job_id):
        """Pause the worker after its first lock release publishing a terminal job.

        Only scheduling is controlled; the production state and methods are intact.
        A competing poll/enqueue can now inspect that externally visible boundary.
        """
        arrived, release = Event(), Event()
        condition = queue.cv

        class Boundary:
            stopped = False

            def __getattr__(self, name):
                return getattr(condition, name)

            def __enter__(self):
                return condition.__enter__()

            def __exit__(self, *args):
                job = queue.jobs.get(job_id)
                stop = (not self.stopped and current_thread() is queue.worker and
                        job is not None and job.state in ("done", "cancelled", "failed"))
                if stop:
                    self.stopped = True
                result = condition.__exit__(*args)
                if stop:
                    arrived.set()
                    release.wait(5)
                return result

        queue.cv = Boundary()
        self.addCleanup(release.set)
        return arrived, release

    def test_completion_publishes_result_and_cleanup_before_idle_snapshot(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                def execute(job, queue):
                    queue.claim(job, lambda: None)
                    if interrupted:
                        queue.cancel("owner", job.id)
                    return ({"value": "final image"},)

                q = self.make(execute)
                arrived, release = self.completion_boundary(q, "last-job")
                q.enqueue("last-job", "owner", ["prompt"], object())
                try:
                    self.assertTrue(arrived.wait(3), "completion boundary not reached")
                    state, result = q.snapshot("owner")
                    self.assertFalse(state["busy"])
                    self.assertEqual(state["rows"][0]["state"], "cancelled" if interrupted else "done")
                    self.assertGreater(state["result_seq"], 0)
                    self.assertEqual(result, ({"value": "final image"},))
                    self.assertEqual(q.jobs["last-job"].args, ())
                    self.assertIsNone(q.jobs["last-job"].context)
                    # Even an OFF client sees pending delivery and will poll to ACK.
                    self.assertIsNone(q.snapshot("owner", state["result_seq"])[1])
                finally:
                    release.set()
                    q.close()
                    q.worker.join(3)
                self.assertFalse(q.worker.is_alive())

    def test_completion_keeps_the_32nd_client_slot_reserved(self):
        def execute(job, queue):
            queue.claim(job, lambda: None)
            return (job.owner,)

        q = self.make(execute)
        arrived, release = self.completion_boundary(q, "last-job")
        for n in range(31):
            q.enqueue("prefill-" + str(n), n, ["prompt"], None)
        with q.cv:
            self.assertTrue(q.cv.wait_for(lambda: len(q.latest) == 31, timeout=3))
        q.enqueue("last-job", "last-owner", ["prompt"], None)
        try:
            self.assertTrue(arrived.wait(3), "completion boundary not reached")
            self.assertFalse(q.has_work())
            with self.assertRaisesRegex(ValueError, "pending results"):
                q.enqueue("extra", "33rd-owner", ["prompt"], None)
            self.assertEqual(len(q.latest), 32)
            self.assertEqual(q.snapshot("last-owner")[1], ("last-owner",))
        finally:
            release.set()
            q.close()
            q.worker.join(3)
        self.assertFalse(q.worker.is_alive())



class ReForgePrecisionTests(unittest.TestCase):
    def test_same_checkpoint_restores_precision_after_failure(self):
        from types import SimpleNamespace
        from forge_generation_queue.snapshot import ReForgeJobSettings

        class Options:
            def __init__(self, data):
                self.data = data
            def __getattr__(self, key):
                if key in self.data:
                    return self.data[key]
                raise AttributeError(key)
            def save(self):
                raise AssertionError("Queued options must not be saved")

        class Styles:
            styles = {}

        with tempfile.TemporaryDirectory() as directory:
            filename = str(Path(directory) / "checkpoint.safetensors")
            Path(filename).touch()
            info = SimpleNamespace(filename=filename, title="Test model")
            cache = SimpleNamespace(filename=filename, weights_info={"selected": "Automatic"})
            data = dict.fromkeys(ReForgeJobSettings.current_model_options, "Automatic")
            data.update(sd_model_checkpoint=info.title, sd_vae_overrides_per_model_preferences=True)
            shared = SimpleNamespace(opts=Options(data), prompt_styles=Styles())
            calls = []
            def reload(*, info, forced_reload):
                requested = shared.opts.sd_unet_dtype
                calls.append((requested, forced_reload))
                if forced_reload:
                    cache.weights_info["selected"] = requested
                return cache

            models = SimpleNamespace(
                checkpoint_aliases={info.title: info},
                get_closet_checkpoint_match={info.title: info}.get,
                reload_model_weights=reload,
                model_data=SimpleNamespace(loaded_sd_models=[cache]),
            )
            vae = SimpleNamespace(reload_vae_weights=lambda model: None)
            settings = ReForgeJobSettings(shared, models, vae, (), current_reforge=True)
            from unittest.mock import Mock, patch
            import sys

            native = Mock(return_value="TE: selected")
            modules = SimpleNamespace(sd_text_encoder=SimpleNamespace(from_ui_value=native))
            pinned = ReForgeJobSettings(shared, models, vae, ("sd_text_encoder",), current_reforge=True)
            with patch.dict(sys.modules, {"modules": modules}):
                selected = ["TE: selected"]
                self.assertEqual(pinned.capture((selected,))["options"]["sd_text_encoder"],
                                 "TE: selected")
                native.assert_called_once_with(selected, previous="Automatic")
                self.assertEqual(pinned.capture((selected,), {"sd_text_encoder": "None"})
                                 ["options"]["sd_text_encoder"], "None")
                self.assertEqual(shared.opts.sd_text_encoder, "Automatic")
            snap = settings.capture((), {"sd_unet_dtype": "float16"})
            with self.assertRaisesRegex(RuntimeError, "generation failed"):
                with settings.activate(snap):
                    self.assertEqual(shared.opts.sd_unet_dtype, "float16")
                    self.assertEqual(cache.weights_info["selected"], "float16")
                    raise RuntimeError("generation failed")
            self.assertEqual(shared.opts.sd_unet_dtype, "Automatic")
            self.assertEqual(cache.weights_info["selected"], "Automatic")
            self.assertEqual(calls, [("float16", True), ("Automatic", True)])
            with settings.activate(settings.capture(())):
                self.assertEqual(cache.weights_info["selected"], "Automatic")
            self.assertEqual(calls[-1], ("Automatic", False))


if __name__ == "__main__":
    unittest.main()
