"""Connect the queue to the native txt2img events of Forge Neo and reForge."""

import inspect
import json
import re
import sys
from functools import wraps
from pathlib import Path

import gradio as gr
from PIL import Image
from modules import script_callbacks, shared

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from forge_generation_queue.queue import GalleryPreview, GenerationQueue
from forge_generation_queue.i18n import translate
from forge_generation_queue.snapshot import ReForgeJobSettings, install_job_settings

OPTION = "forge_generation_queue_enabled"
TOKEN = re.compile(r"^[a-f0-9]{32}$")
ui = {}
manager = None
job_settings = None
gradio_major = gr.__version__.split(".", 1)[0]
legacy_gradio = gradio_major == "3"
reforge_gradio6 = gradio_major == "6"
reforge_host = legacy_gradio or reforge_gradio6


def settings():
    shared.opts.add_option(OPTION, shared.OptionInfo(
        False, translate("Enable generation queue (txt2img)"),
        section=("forge_generation_queue", translate("Generation Queue")),
    ).info(translate("Queue one job per Generate click. Add to Quicksettings manually.")))


def reset_ui():
    global manager
    if manager is not None:
        manager.close()
    manager = None
    ui.clear()


def poll_pending(payload, request: gr.Request):
    try:
        poll_id = json.loads(payload).get("poll_id")
    except (ValueError, TypeError, AttributeError):
        poll_id = None
    unavailable = ui.get("unavailable", False)
    message = translate("Could not connect the generation queue. Check the Forge startup log.") if unavailable else ""
    return json.dumps(dict(ready=False, unavailable=unavailable, message=message, poll_id=poll_id))


def build_panel():
    with gr.Column(elem_id="forge_generation_queue_panel"):
        gr.HTML('<div id="fq_content" aria-live="polite"></div>')
        ui["request"] = gr.Textbox(value="", elem_classes=["fq-bridge"], show_label=False)
        ui["status"] = gr.Textbox(value="", elem_classes=["fq-bridge"], show_label=False)
        ui["poll"] = gr.Button("Queue status", elem_id="fq_poll", elem_classes=["fq-bridge"])
        # Register events during UI construction. Re-entering `with demo` after
        # launch would recreate Gradio's app object and its authentication state.
        # One status handler for Gradio's reliable initial load and later polls.
        demo = gr.context.Context.root_block
        poll_args = dict(fn=poll_pending, inputs=[ui["request"]], outputs=[ui["status"]],
                         queue=False, show_progress="hidden", api_name=False)
        poll_js = "async () => [await window.forgeGenerationQueue.pollArgs()]"
        done_js = "value => {window.forgeGenerationQueue.pollFinished(value); return [];}"
        if legacy_gradio:
            for bind in (demo.load, ui["poll"].click):
                bind(**poll_args, _js=poll_js).then(
                    fn=None, inputs=[ui["status"]], _js=done_js,
                    queue=False, show_progress="hidden")
            return
        status_event = gr.on(triggers=[demo.load, ui["poll"].click],
                             **poll_args, js=poll_js, trigger_mode="multiple")
        # .then runs after both success and transport/backend failure. A textbox
        # change alone never reports failed requests, leaving the client locked.
        status_event.then(fn=None, inputs=[ui["status"]],
                             js=done_js,
                             queue=False, show_progress="hidden")


def after_component(component, **kwargs):
    if kwargs.get("elem_id") == "txt2img_generate" and "poll" not in ui:
        build_panel()


def owner_for(token, request):
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError("Invalid client ID. Reload the page.")
    return (getattr(request, "username", None), token)


def protect_gallery(result, save_preview):
    # Gradio 4 wraps the gallery in an update dict; Gradio 3 returns the list.
    gallery = result[0]
    items = gallery.get("value") if isinstance(gallery, dict) else gallery
    if not isinstance(items, (list, tuple)):
        return result

    def protect(image):
        if isinstance(image, Image.Image) and getattr(image, "already_saved_as", None):
            return GalleryPreview(image, save_preview)
        return image

    protected = [(protect(item[0]), item[1]) if isinstance(item, (tuple, list)) and len(item) == 2
                 else protect(item) for item in items]
    return (dict(gallery, value=protected) if isinstance(gallery, dict) else protected, *result[1:])


def execute(job, engine, save_preview, output_count):
    from modules import call_queue, progress, txt2img
    from modules_forge import main_thread

    # Reuse the native GPU lock and native txt2img entry point. Keep ALL state
    # cleanup inside the lock so a following img2img/API job cannot be reset.
    with call_queue.queue_lock:
        if reforge_gradio6:
            from modules_forge import multigpu
            multigpu.sync_thread_device()

        def begin():
            shared.state.begin(job=job.id)
            progress.start_task(job.id)

        if not engine.claim(job, begin):
            return None
        failure = []

        def generate():
            try:
                # ContextVars must be activated ON Forge's generation thread,
                # not on this FIFO worker (run_and_wait_result crosses threads).
                def run():
                    if reforge_gradio6:
                        multigpu.sync_thread_device()
                    with job_settings.activate(job.settings):
                        return txt2img.txt2img_function(job.id, job.context, *job.args)

                result = main_thread.run_and_wait_result(run)
                if result is None:
                    raise RuntimeError(getattr(main_thread, "last_exception", None) or "Could not retrieve the generation result.")
                return result
            except Exception as exc:
                failure.append(exc)
                raise

        try:
            extra_outputs = [None] * (output_count - 3) + ["", ""]
            result = call_queue.wrap_gradio_call_no_job(generate, extra_outputs=extra_outputs, add_stats=True)()
            # External Interrupt follows the same cancellation state as the row's ×.
            if shared.state.interrupted or shared.state.stopping_generation:
                job.cancel_requested = True
            if failure:
                raise failure[0]
            progress.record_results(job.id, result)
            return protect_gallery(result, save_preview)
        finally:
            progress.finish_task(job.id)
            shared.state.end()
            shared.state.skipped = False
            shared.state.interrupted = False
            shared.state.stopping_generation = False
            if not reforge_host:
                from modules.ui import cleanup
                cleanup()


def interrupt(job):
    from modules import progress
    # Never interrupt a different tab's or API client's job.
    if progress.current_task == job.id:
        shared.state.interrupt()


def install(demo, app):
    global manager, job_settings
    if demo is None or "poll" not in ui or getattr(demo, "_forge_queue_installed", False):
        return
    from modules import sd_models, txt2img

    if legacy_gradio:
        events = list(zip(demo.fns, demo.dependencies, strict=True))
    else:
        events = [(fn, None) for fn in demo.fns.values()]
    candidates = [(fn, dep) for fn, dep in events if fn.fn is not None
                  and inspect.unwrap(fn.fn) is txt2img.txt2img]
    poll_events = [(fn, dep) for fn, dep in events if fn.fn is poll_pending]
    output_count = 4 if reforge_host else 5
    reforge_outputs = ("txt2img_gallery", "generation_info_txt2img",
                      "html_info_txt2img", "html_log_txt2img")
    # Fail closed if Forge changes the event contract. Do not guess input offsets
    # or replace unrelated functions (upscale/img2img/extensions remain untouched).
    if (not candidates or len(poll_events) != (2 if legacy_gradio else 1)
            or any(len(fn.outputs) != output_count or (dep["js"] if dep else fn.js) != "submit"
                   or (reforge_gradio6 and tuple(getattr(block, "elem_id", None)
                       for block in fn.outputs) != reforge_outputs)
                   for fn, dep in candidates)):
        print("[Generation Queue] Unsupported txt2img event contract; native Generate unchanged.")
        ui["unavailable"] = True
        return
    components = {getattr(block, "elem_id", None): block for block in demo.blocks.values()}
    if reforge_host:
        from modules import sd_vae
        # Quicksettings apply on change. Values on the Settings tab are drafts
        # until Apply; capture those from server options instead.
        quicksettings = shared.opts.quicksettings_list if not shared.cmd_opts.freeze_settings else ()
        keys = (ReForgeJobSettings.current_model_options if reforge_gradio6
                else ReForgeJobSettings.model_options)
        selection_keys = tuple(key for key in keys
                               if key in quicksettings and f"setting_{key}" in components)
        model_ids = tuple(f"setting_{key}" for key in selection_keys)
        job_settings = ReForgeJobSettings(shared, sd_models, sd_vae, selection_keys,
                                          current_reforge=reforge_gradio6)
    else:
        model_ids = ("setting_sd_model_checkpoint", "setting_sd_modules", "forge_ui_dtype")
        if any(key not in components for key in model_ids):
            print("[Generation Queue] Model selection inputs unavailable; native Generate unchanged.")
            ui["unavailable"] = True
            return
        from modules_forge import main_entry
        job_settings = install_job_settings(shared, main_entry, sd_models)
    creator = getattr(txt2img, "txt2img_create_processing", None)
    parameters = list(inspect.signature(creator).parameters) if creator else []
    override_index = parameters.index("override_settings_texts") - 2 if "override_settings_texts" in parameters else None
    gallery = candidates[0][0].outputs[0]
    media_outputs = None
    media_components = []
    if reforge_gradio6:
        # reForge's native follow-up reads result metadata to expose video/audio.
        # Queued results arrive through poll(), not the native submission reply.
        from modules import ui_common
        media_components = [components.get(key) for key in ("txt2img_video", "txt2img_audio")]
        if all(component is not None for component in media_components):
            media_outputs = ui_common.media_outputs
        else:
            media_components = []
    poll_count = output_count + len(media_components)

    def save_preview(image):
        if legacy_gradio:
            return gallery.pil_to_temp_file(image, dir=gallery.DEFAULT_TEMP_DIR)
        return gr.processing_utils.save_pil_to_cache(image, cache_dir=gallery.GRADIO_CACHE, format=gallery.format)

    manager = GenerationQueue(lambda job, engine: execute(job, engine, save_preview, output_count), interrupt)
    engine = manager

    def route(original):
        @wraps(original)
        def routed(id_task, request: gr.Request, *args):
            native_count = len(args) - len(model_ids)
            args, selection = args[:native_count], args[native_count:]
            if not isinstance(id_task, str) or not id_task.startswith("fq:"):
                if engine.has_work():
                    gr.Warning(translate("Wait for the accepted queue jobs to finish."))
                    return tuple(gr.skip() for _ in range(output_count))
                return original(id_task, request, *args)
            try:
                if not getattr(shared.opts, OPTION, False):
                    raise ValueError("Generation queue is OFF.")
                _, token, nonce = id_task.split(":")
                owner = owner_for(token, request)
                if not TOKEN.fullmatch(nonce):
                    raise ValueError("Invalid job ID.")
                overrides = None
                if override_index is not None:
                    from modules.infotext_utils import create_override_settings_dict
                    overrides = create_override_settings_dict(args[override_index])
                snapshot = job_settings.capture(selection, overrides)
                engine.enqueue(f"task(fq-{nonce})", owner, args, request, snapshot)
            except (ValueError, TypeError, OSError) as exc:
                gr.Warning(translate(str(exc)))
            return tuple(gr.skip() for _ in range(output_count))
        return routed

    def poll(payload, request: gr.Request):
        try:
            data = json.loads(payload)
            owner = owner_for(data.get("token"), request)
            command = data.get("command", "")
            message = ""
            try:
                if command.startswith("cancel:"):
                    if not engine.cancel(owner, command[7:]):
                        message = "Job not found."
            except ValueError as exc:
                message = str(exc)
            wait_for = data.get("wait_for") if not command else None
            state, result = engine.snapshot(owner, int(data.get("ack", 0)), wait_for=wait_for)
            for row in state["rows"]:
                row["error"] = translate(row["error"])
            state.update(enabled=bool(getattr(shared.opts, OPTION, False)),
                         command_id=data.get("command_id"), poll_id=data.get("poll_id"), message=translate(message),
                         ready=True, supports_result_wait=True)
            if result is None:
                result = [gr.skip() for _ in range(poll_count)]
            elif media_outputs is not None:
                result = (*result, *media_outputs(result[1]))
            return (json.dumps(state, ensure_ascii=False), *result)
        except (ValueError, TypeError, AttributeError) as exc:
            return (json.dumps(dict(ready=True, message=translate(str(exc)))), *[gr.skip() for _ in range(poll_count)])

    for fn, dep in poll_events:
        fn.fn = poll
        fn.outputs = [ui["status"], *candidates[0][0].outputs, *media_components]
        if dep is not None:
            dep["outputs"] = [block._id for block in fn.outputs]
    for fn, dep in candidates:
        input_count = len(fn.inputs)
        fn.inputs = [*fn.inputs, *(components[key] for key in model_ids)]
        fn.fn = route(fn.fn)
        if dep is not None:
            dep["inputs"] = [block._id for block in fn.inputs]
            dep["js"] = (
                f"(...args) => window.forgeGenerationQueue.submitWithSelection({input_count}, {len(model_ids)}, args)")
            continue
        if reforge_gradio6:
            fn.js = (f"(...args) => window.forgeGenerationQueue.submitWithSelection("
                     f"{input_count}, {len(model_ids)}, args)")
        else:
            fn.js = f"(...args) => window.forgeGenerationQueue.submitSnapshot({input_count}, ...args)"
        fn.trigger_mode = "multiple"
        fn.concurrency_limit = 1
        fn.concurrency_id = "forge_generation_queue_submit"
    # Native .then(cleanup) must not unload a previous OOM's model while an
    # accepted reservation is starting. The worker runs cleanup under the lock.
    if not reforge_host:
        from modules.ui import cleanup
        candidate_ids = {fn._id for fn, _ in candidates}
        for fn in demo.fns.values():
            if fn.trigger_after in candidate_ids and fn.fn is cleanup:
                def after_submit():
                    if not engine.has_work():
                        cleanup()
                fn.fn = after_submit
    demo._forge_queue_installed = True
    demo.config = demo.get_config_file()
    print("[Generation Queue] txt2img connected; enable in Settings / Generation Queue.")


script_callbacks.on_ui_settings(settings)
script_callbacks.on_before_ui(reset_ui)
script_callbacks.on_after_component(after_component)
script_callbacks.on_app_started(install)
script_callbacks.on_before_reload(reset_ui)
