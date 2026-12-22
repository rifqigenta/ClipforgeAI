import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

import app.main as main
from app.services import editing_render_service as render_service
from app.services.clip_storage import ClipOutputStore
from app.services.editing_configuration import configuration_for_variant
from app.services.broll_service import create_broll_plan
from app.services.media_asset_library import AssetMetadataUpdate, LocalAssetLibrary
from app.services.sound_design_service import create_sound_design_plan
from app.services.editing_render_service import InvalidEditingInput, RenderFailed, run_editing_render
from app.services.job_manager import InProcessJobManager
from app.services.resource_limiter import MediaResourceLimiter


def wait_for_status(manager, job_id, expected, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = manager.get(job_id)
        if job and job["status"] in expected:
            return job
        time.sleep(0.005)
    raise AssertionError(f"Job {job_id} did not reach {expected}")


def create_managed_clip(store, filename=None):
    with store.writing(filename) as path:
        path.write_bytes(b"synthetic managed source")
    return path


def valid_request():
    return {
        "input_clip_filename": "a" * 32 + ".mp4",
        "source_start_seconds": 0.0,
        "duration_seconds": 10.0,
        "fps": 30,
        "configuration": configuration_for_variant("editorial_classic").model_dump(mode="json"),
        "captions": [],
    }


class FakeProcess:
    def __init__(self, stdout=b"", stderr=b"", returncode=0, pid=4321):
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode = returncode
        self.pid = pid
        self.wait_calls = 0

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self.returncode is None:
            raise subprocess.TimeoutExpired("mock", timeout)
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.returncode = -9

    def send_signal(self, value):
        self.sent_signal = value
        self.returncode = 3


class RendererProcessSupervisionTests(unittest.TestCase):
    def test_renderer_diagnostic_never_echoes_arbitrary_caption_or_paths(self):
        diagnostic = render_service._safe_renderer_diagnostic(
            b"private transcript at Z:\\private\\source.mp4: unsupported render"
        )
        self.assertNotIn("private transcript", diagnostic)
        self.assertNotIn("source.mp4", diagnostic)
        self.assertIn("check local browser", diagnostic)
        self.assertIn("workspace is locked", render_service._safe_renderer_diagnostic(
            b"Another renderer process is active, or a stale renderer lock requires manual review."
        ))

    def setUp(self):
        self.manager = InProcessJobManager()
        self.manager.start()
        reservation = self.manager.reserve()
        self.job = self.manager.submit_controlled_reserved(reservation, lambda _: "never.mp4")
        deadline = time.monotonic() + 1
        while self.manager.get(self.job["job_id"])["status"] != "processing" and time.monotonic() < deadline:
            time.sleep(0.005)
        self.record = self.manager._jobs[self.job["job_id"]]
        from app.services.job_manager import JobControl
        self.control = JobControl(self.manager, self.job["job_id"], self.record.cancel_event)

    def tearDown(self):
        self.manager.shutdown()

    def run_fake(self, process, timeout=1):
        result = {
            "status": "completed",
            "output": "outputs/job/render.mp4",
            "width": 720,
            "height": 1280,
            "fps": 30,
            "duration_seconds": 1.0,
            "audio_preserved": True,
        }
        with patch.object(render_service.subprocess, "Popen", return_value=process) as popen:
            value = render_service._run_renderer(
                node=Path(sys.executable),
                entry=Path("renderer.js"),
                renderer_root=Path.cwd(),
                environment={"PATH": "controlled"},
                input_name="job/source.mp4",
                plan_name="job/plan.json",
                output_name="job/render.mp4",
                job_id=self.job["job_id"],
                control=self.control,
                timeout_seconds=timeout,
            )
        return value, popen

    def test_success_uses_fixed_argument_array_and_bounded_environment(self):
        payload = {
            "status": "completed", "output": "outputs/job/render.mp4", "width": 720,
            "height": 1280, "fps": 30, "duration_seconds": 1.0, "audio_preserved": True,
        }
        process = FakeProcess(stdout=json.dumps(payload).encode(), stderr=b"x" * 20000)
        result, popen = self.run_fake(process)
        self.assertEqual(result, payload)
        call = popen.call_args
        self.assertIsInstance(call.args[0], list)
        self.assertFalse(call.kwargs["shell"])
        self.assertEqual(call.kwargs["env"], {"PATH": "controlled"})
        captured = render_service._BoundedCapture(render_service.MAX_DIAGNOSTIC_BYTES)
        captured.read_from(io.BytesIO(b"x" * (render_service.MAX_DIAGNOSTIC_BYTES * 4)))
        self.assertEqual(captured.total, render_service.MAX_DIAGNOSTIC_BYTES * 4)
        self.assertEqual(len(captured.data), render_service.MAX_DIAGNOSTIC_BYTES)
        self.assertTrue(captured.exceeded.is_set())

    def test_nonzero_exit_and_malformed_output_are_sanitized_failures(self):
        with patch.object(render_service.subprocess, "Popen", return_value=FakeProcess(stderr=b"private transcript" * 100, returncode=2)):
            with self.assertRaisesRegex(RenderFailed, "renderer failed"):
                self.run_fake(FakeProcess(stderr=b"private transcript", returncode=2))
        with patch.object(render_service.subprocess, "Popen", return_value=FakeProcess(stdout=b"not-json")):
            with self.assertRaisesRegex(RenderFailed, "invalid result"):
                self.run_fake(FakeProcess(stdout=b"not-json"))

    def test_excessive_stdout_is_rejected(self):
        process = FakeProcess(stdout=b"x" * (render_service.MAX_STDOUT_BYTES + 1))
        with patch.object(render_service.subprocess, "Popen", return_value=process):
            with self.assertRaisesRegex(RenderFailed, "excessive output"):
                self.run_fake(process)

    def test_timeout_terminates_and_reaps_process(self):
        process = FakeProcess(returncode=None)

        def terminate(fake, _group):
            fake.returncode = -9

        with patch.object(render_service.subprocess, "Popen", return_value=process), patch.object(
            render_service, "_terminate_process_tree", side_effect=terminate
        ) as terminate_tree:
            with self.assertRaises(render_service.RenderTimedOut):
                self.run_fake(process, timeout=0)
        terminate_tree.assert_called_once()
        self.assertGreater(process.wait_calls, 0)

    def test_cancellation_terminates_and_reaps_renderer_process(self):
        process = FakeProcess(returncode=None)
        self.control.cancel_event.set()
        with patch.object(render_service.subprocess, "Popen", return_value=process), patch.object(
            render_service, "_terminate_process_tree", side_effect=lambda fake, _group: setattr(fake, "returncode", -9)
        ) as terminate_tree:
            with self.assertRaises(render_service.JobCancelled):
                self.run_fake(process, timeout=5)

        terminate_tree.assert_called_once_with(process, os.name != "nt")
        self.assertGreater(process.wait_calls, 0)

    def test_process_tree_termination_escalates_after_grace_period(self):
        process = FakeProcess(returncode=None)

        def wait(timeout=None):
            process.wait_calls += 1
            if process.wait_calls == 1:
                raise subprocess.TimeoutExpired("mock", timeout)
            process.returncode = -9
            return process.returncode

        process.wait = wait
        with patch.object(render_service.os, "name", "posix"), patch.object(
            render_service.os, "killpg", create=True
        ) as killpg, patch.object(render_service.signal, "SIGKILL", 9, create=True):
            render_service._terminate_process_tree(process, process_group=True)
        self.assertEqual(killpg.call_args_list[0].args, (process.pid, signal.SIGTERM))
        self.assertEqual(killpg.call_args_list[1].args, (process.pid, 9))

    def test_windows_renderer_shutdown_is_graceful_before_force_kill_fallback(self):
        process = FakeProcess(returncode=None)
        with patch.object(render_service.os, "name", "nt"), patch.object(
            render_service.subprocess, "run"
        ) as taskkill:
            render_service._terminate_process_tree(process, process_group=False)
        self.assertEqual(process.sent_signal, signal.CTRL_BREAK_EVENT)
        self.assertEqual(process.returncode, 3)
        taskkill.assert_not_called()

    def test_missing_entry_process_creation_is_renderer_unavailable(self):
        with patch.object(
            render_service.subprocess, "Popen", side_effect=OSError("private executable path")
        ):
            with self.assertRaises(render_service.RendererUnavailable):
                render_service._run_renderer(
                    node=Path(sys.executable),
                    entry=Path("renderer.js"),
                    renderer_root=Path.cwd(),
                    environment={"PATH": "controlled"},
                    input_name="job/source.mp4",
                    plan_name="job/plan.json",
                    output_name="job/render.mp4",
                    job_id=self.job["job_id"],
                    control=self.control,
                )

    def test_missing_node_reports_renderer_unavailable(self):
        with patch.object(render_service.shutil, "which", return_value=None):
            with self.assertRaises(render_service.RendererUnavailable):
                render_service.ensure_renderer_available(Path("renderer"))


class EditingRenderLifecycleTests(unittest.TestCase):
    def test_render_registers_one_managed_output_and_removes_only_job_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clips = root / "clips"
            store = ClipOutputStore(lambda: clips)
            source = create_managed_clip(store, "a" * 32 + ".mp4")
            renderer_root = root / "renderer"
            renderer_root.mkdir()
            manager = InProcessJobManager()
            manager.start()

            def render(**kwargs):
                target = kwargs["renderer_root"] / "workspace" / "outputs" / kwargs["output_name"].split("/")[0] / "render.mp4"
                target.write_bytes(b"synthetic rendered output")
                return {
                    "status": "completed", "output": "outputs/" + kwargs["output_name"], "width": 720,
                    "height": 1280, "fps": 30, "duration_seconds": 10.0, "audio_preserved": True,
                }

            request_data = valid_request()
            limiter = MediaResourceLimiter()
            with patch.object(render_service, "ensure_renderer_available", return_value=(renderer_root, renderer_root / "dist/src/cli.js", {})), patch.object(
                render_service, "_find_program", return_value=Path(sys.executable)
            ), patch.object(render_service, "get_video_duration", side_effect=[20.0, 10.0]), patch.object(
                render_service, "has_video_stream", return_value=True
            ), patch.object(render_service, "_run_renderer", side_effect=render):
                submitted = manager.submit_controlled_reserved(
                    manager.reserve(),
                    lambda control: run_editing_render(
                        control=control,
                        limiter=limiter,
                        store=store,
                        clips_directory=clips,
                        renderer_root=renderer_root,
                        request=request_data,
                    ),
                )
                completed = wait_for_status(manager, submitted["job_id"], {"completed"})
            self.assertTrue(store.contains(completed["output_filename"]))
            clips_after = store.list_clips()["clips"]
            self.assertEqual(len(clips_after), 2)
            self.assertEqual(list((renderer_root / "workspace" / "inputs").iterdir()), [])
            self.assertEqual(list((renderer_root / "workspace" / "plans").iterdir()), [])
            self.assertEqual(list((renderer_root / "workspace" / "outputs").iterdir()), [])
            manager.shutdown()

    def test_failed_render_registers_no_output_and_cleans_job_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clips = root / "clips"
            store = ClipOutputStore(lambda: clips)
            create_managed_clip(store, "a" * 32 + ".mp4")
            renderer_root = root / "renderer"
            renderer_root.mkdir()
            manager = InProcessJobManager()
            manager.start()
            with patch.object(render_service, "ensure_renderer_available", return_value=(renderer_root, renderer_root / "dist/src/cli.js", {})), patch.object(
                render_service, "_find_program", return_value=Path(sys.executable)
            ), patch.object(render_service, "get_video_duration", return_value=20.0), patch.object(
                render_service, "has_video_stream", return_value=True
            ), patch.object(render_service, "_run_renderer", side_effect=RenderFailed("raw internal detail")):
                submitted = manager.submit_controlled_reserved(
                    manager.reserve(),
                    lambda control: run_editing_render(
                        control=control,
                        limiter=MediaResourceLimiter(),
                        store=store,
                        clips_directory=clips,
                        renderer_root=renderer_root,
                        request=valid_request(),
                    ),
                )
                failed = wait_for_status(manager, submitted["job_id"], {"failed"})
            self.assertEqual(failed["error"], "Render failed.")
            self.assertNotIn("output_filename", failed)
            self.assertEqual(len(store.list_clips()["clips"]), 1)
            self.assertEqual(list((renderer_root / "workspace" / "outputs").iterdir()), [])
            manager.shutdown()

    def test_partial_output_registration_never_becomes_managed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = ClipOutputStore(lambda: root / "clips")
            rendered = root / "rendered.mp4"
            rendered.write_bytes(b"complete output")
            with patch.object(store, "record_published_identity", side_effect=RuntimeError("private registration detail")):
                with self.assertRaises(render_service.OutputRegistrationFailed):
                    render_service._publish_to_managed_store(rendered, store)
            self.assertEqual(store.list_clips()["clips"], [])

    def test_approved_broll_and_sound_plans_are_staged_and_reach_renderer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clips = root / "clips"
            store = ClipOutputStore(lambda: clips)
            create_managed_clip(store, "a" * 32 + ".mp4")
            library = LocalAssetLibrary(root / "library")
            library._prepare()
            footage = root / "library" / "footage" / "ocean.mp4"
            music = root / "library" / "music" / "calm.wav"
            footage.write_bytes(b"synthetic footage")
            music.write_bytes(b"synthetic music")
            with patch.object(library, "_probe", return_value=(12.0, 320, 240)):
                library.scan("footage")
                library.scan("music")
            footage_id = library.list_assets("footage")[0]["asset_id"]
            music_id = library.list_assets("music")[0]["asset_id"]
            library.update_metadata(footage_id, AssetMetadataUpdate(tags=["ocean"], description="ocean coast", provenance="User-provided footage", rights_status="public_domain", approved_for_use=True))
            library.update_metadata(music_id, AssetMetadataUpdate(tags=["cinematic"], provenance="User-provided soundtrack", rights_status="public_domain", approved_for_use=True))
            assets = library.available_approved_assets()
            broll = create_broll_plan(text="ocean coast story", duration=10, style_family_id="cinematic_storytelling", strategy="licensed_local_when_available", assets=assets)
            sound = create_sound_design_plan(duration=10, style_family_id="cinematic_storytelling", enabled=True, assets=assets)
            request = valid_request()
            request["broll_plan"] = broll.model_dump(mode="json")
            request["sound_design_plan"] = sound.model_dump(mode="json")
            renderer_root = root / "renderer"
            renderer_root.mkdir()
            manager = InProcessJobManager()
            manager.start()

            def render(**kwargs):
                plan = json.loads((renderer_root / "workspace" / "plans" / kwargs["plan_name"]).read_text(encoding="utf-8"))
                self.assertEqual(plan["broll_plan"]["placements"][0]["asset_file"], f"assets/{footage_id}.mp4")
                self.assertEqual(plan["sound_design_plan"]["layers"][0]["asset_file"], f"assets/{music_id}.wav")
                self.assertTrue((renderer_root / "workspace" / "inputs" / kwargs["input_name"].split("/")[0] / "assets" / f"{footage_id}.mp4").is_file())
                output = renderer_root / "workspace" / "outputs" / kwargs["output_name"]
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(b"rendered video")
                return {"status": "completed", "output": "outputs/" + kwargs["output_name"], "width": 720,
                        "height": 1280, "fps": 30, "duration_seconds": 10.0, "audio_preserved": True}

            def mix(**kwargs):
                self.assertEqual(len(kwargs["layers"]), 1)
                self.assertTrue(kwargs["layers"][0][1].is_file())
                kwargs["output"].write_bytes(b"mixed rendered video")

            with patch.object(render_service, "ensure_renderer_available", return_value=(renderer_root, renderer_root / "dist/src/cli.js", {})), patch.object(
                render_service, "_find_program", side_effect=[Path(sys.executable), Path(sys.executable)]
            ), patch.object(render_service, "get_video_duration", side_effect=[20.0, 10.0, 10.0]), patch.object(
                render_service, "has_video_stream", return_value=True
            ), patch.object(render_service, "_run_renderer", side_effect=render), patch.object(
                render_service, "_run_audio_mix", side_effect=mix
            ):
                submitted = manager.submit_controlled_reserved(
                    manager.reserve(),
                    lambda control: run_editing_render(control=control, limiter=MediaResourceLimiter(), store=store,
                        clips_directory=clips, renderer_root=renderer_root, request=request, asset_library=library),
                )
                completed = wait_for_status(manager, submitted["job_id"], {"completed", "failed"})
            self.assertEqual(completed["status"], "completed", completed)
            self.assertTrue(store.contains(completed["output_filename"]))
            self.assertEqual(list((renderer_root / "workspace" / "inputs").iterdir()), [])
            manager.shutdown()


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools are unavailable")
class LocalAudioMixIntegrationTests(unittest.TestCase):
    def test_source_gain_is_renderable_without_additional_asset_layers(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rendered = root / "render.mp4"
            mixed = root / "mixed.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=320x240:r=24:d=1",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1", "-c:v", "libx264",
                "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(rendered),
            ], check=True, timeout=20, shell=False)
            render_service._run_audio_mix(
                ffmpeg=Path(shutil.which("ffmpeg")), rendered=rendered, output=mixed, layers=[],
                duration=1.0, source_gain=0.8, source_has_audio=True,
                control=SimpleNamespace(cancel_event=threading.Event()),
            )
            self.assertTrue(mixed.is_file())
            self.assertTrue(render_service.has_video_stream(str(mixed)))

    def test_sidechain_mix_is_limited_and_keeps_video_duration(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rendered = root / "render.mp4"
            music = root / "music.wav"
            mixed = root / "mixed.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=320x240:r=24:d=2",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2", "-c:v", "libx264",
                "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(rendered),
            ], check=True, timeout=20, shell=False)
            subprocess.run([
                "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=2",
                "-c:a", "pcm_s16le", str(music),
            ], check=True, timeout=20, shell=False)
            layer = {"role": "music", "duration": 2.0, "start": 0.0, "volume": 0.35,
                     "fade_in": 0.2, "fade_out": 0.5, "duck_under_speech": True}
            render_service._run_audio_mix(
                ffmpeg=Path(shutil.which("ffmpeg")), rendered=rendered, output=mixed,
                layers=[(layer, music)], duration=2.0, source_gain=0.9,
                source_has_audio=True, control=SimpleNamespace(cancel_event=threading.Event()),
            )
            self.assertLessEqual(render_service.get_video_duration(str(mixed)), 2.12)
            probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", str(mixed)],
                                   check=True, capture_output=True, text=True, timeout=10, shell=False)
            self.assertTrue(any(stream.get("codec_type") == "audio" for stream in json.loads(probe.stdout)["streams"]))
            peak = subprocess.run(["ffmpeg", "-i", str(mixed), "-af", "volumedetect", "-f", "null", "NUL"],
                                  capture_output=True, text=True, timeout=10, shell=False)
            maximum = re.search(r"max_volume: (-?[0-9.]+) dB", peak.stderr)
            self.assertIsNotNone(maximum)
            self.assertLessEqual(float(maximum.group(1)), 0.5)


class EditingJobApiTests(unittest.TestCase):
    def setUp(self):
        self.manager = InProcessJobManager()
        self.manager.start()
        self.previous_manager = getattr(main.app.state, "clip_job_manager", None)
        main.app.state.clip_job_manager = self.manager
        self.temp = tempfile.TemporaryDirectory()
        self.clips = Path(self.temp.name) / "clips"
        self.store = ClipOutputStore(lambda: self.clips)
        create_managed_clip(self.store, "a" * 32 + ".mp4")
        self.store_patch = patch.object(main, "clip_output_store", self.store)
        self.dir_patch = patch.object(main, "CLIPS_DIR", self.clips)
        self.store_patch.start()
        self.dir_patch.start()

    def tearDown(self):
        self.store_patch.stop()
        self.dir_patch.stop()
        main.app.state.clip_job_manager = self.previous_manager
        self.manager.shutdown()
        self.temp.cleanup()

    def test_valid_submission_status_and_output_retrieval(self):
        request = main.EditingJobRequest.model_validate(valid_request())

        def fake_render(**kwargs):
            with kwargs["store"].writing() as output:
                output.write_bytes(b"registered output")
                return output.name

        with patch.object(main, "ensure_renderer_available"), patch.object(
            main, "validate_source_clip", return_value=Path("managed.mp4")
        ), patch.object(main, "run_editing_render", side_effect=fake_render):
            submitted = main.submit_editing_job(request)
            self.assertEqual(submitted["status"], "queued")
            completed = wait_for_status(self.manager, submitted["job_id"], {"completed"})
        self.assertEqual(main.get_clip_job(submitted["job_id"])["status"], "completed")
        response = main.get_editing_job_output(submitted["job_id"], range_header=None)
        self.assertEqual(response.status_code, 200)
        response._handle.close()
        self.assertEqual(completed["metadata"]["kind"], "remotion_editing_render")

    def test_invalid_configuration_and_unmanaged_input_are_rejected(self):
        invalid = valid_request()
        invalid["configuration"]["style_variant_id"] = "unknown-style"
        with self.assertRaises(ValidationError):
            main.EditingJobRequest.model_validate(invalid)

        request = main.EditingJobRequest.model_validate(valid_request())
        with patch.object(main, "ensure_renderer_available"), patch.object(
            main, "validate_source_clip", side_effect=InvalidEditingInput("raw private path")
        ):
            with self.assertRaises(HTTPException) as raised:
                main.submit_editing_job(request)
        self.assertEqual(raised.exception.status_code, 422)
        self.assertEqual(raised.exception.detail, "Invalid input clip.")

        invalid_caption = valid_request()
        invalid_caption["captions"] = [{"text": "private transcript text", "start": 0, "end": 2, "words": [], "path": "x"}]
        response = TestClient(main.app).post("/jobs/editing", json=invalid_caption)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["fields"][0]["field"], "captions.0.path")
        self.assertNotIn("private transcript text", response.text)

    def test_cancel_queued_job_and_reject_cancellation_after_completion(self):
        entered = threading.Event()
        release = threading.Event()
        blocker = self.manager.submit(lambda: (entered.set(), release.wait(2), "blocker.mp4")[-1])
        self.assertTrue(entered.wait(1))
        request = main.EditingJobRequest.model_validate(valid_request())
        with patch.object(main, "ensure_renderer_available"), patch.object(
            main, "validate_source_clip", return_value=Path("managed.mp4")
        ), patch.object(main, "run_editing_render") as renderer:
            submitted = main.submit_editing_job(request)
            result = main.cancel_editing_job(submitted["job_id"])
            self.assertEqual(result["status"], "cancellation_requested")
            self.assertEqual(self.manager.get(submitted["job_id"])["status"], "cancelled")
            release.set()
            wait_for_status(self.manager, blocker["job_id"], {"completed"})
            time.sleep(0.03)
            renderer.assert_not_called()
        with self.assertRaises(HTTPException) as raised:
            main.cancel_editing_job(blocker["job_id"])
        self.assertEqual(raised.exception.status_code, 409)

    def test_cancel_while_waiting_for_shared_media_permit_does_not_spawn(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_store = self.store
            renderer_root = root / "renderer"
            renderer_root.mkdir()
            render_limiter = MediaResourceLimiter()
            source_path = self.clips / ("a" * 32 + ".mp4")
            with render_limiter.acquire():
                with patch.object(render_service, "ensure_renderer_available", return_value=(renderer_root, renderer_root / "dist/src/cli.js", {})), patch.object(
                    render_service, "_find_program", return_value=Path(sys.executable)
                ), patch.object(render_service, "get_video_duration", return_value=20.0), patch.object(
                    render_service, "has_video_stream", return_value=True
                ), patch.object(render_service, "_run_renderer") as runner:
                    submitted = self.manager.submit_controlled_reserved(
                        self.manager.reserve(),
                        lambda control: run_editing_render(
                            control=control,
                            limiter=render_limiter,
                            store=source_store,
                            clips_directory=self.clips,
                            renderer_root=renderer_root,
                            request=valid_request(),
                        ),
                    )
                    deadline = time.monotonic() + 1
                    while self.manager.get(submitted["job_id"])["stage"] != "waiting_for_resources" and time.monotonic() < deadline:
                        time.sleep(0.005)
                    self.assertEqual(self.manager.cancel(submitted["job_id"]), "accepted")
                    cancelled = wait_for_status(self.manager, submitted["job_id"], {"cancelled"})
                    self.assertEqual(cancelled["status"], "cancelled")
                    runner.assert_not_called()
            with render_limiter.try_acquire() as acquired:
                self.assertTrue(acquired)


if __name__ == "__main__":
    unittest.main()
