"""Per-job settings on Forge's generation thread; UI settings stay live.

Keep the existing Options/StyleDatabase objects (including imported aliases).
Only their data lookup is scoped, so the UI never sees a running job's options.
Model loading still uses Forge's own refresh/reload functions.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
from pathlib import Path
from threading import RLock, get_ident


def scoped_attribute(obj, attribute):
    existing = getattr(type(obj), "_fq_scoped_attribute", None)
    if existing is not None:
        return existing
    base = type(obj)
    current = ContextVar("forge_queue_" + attribute, default=None)

    class Scoped(base):
        def __getattribute__(self, name):
            value = current.get()
            if name == attribute and value is not None:
                return value
            return super().__getattribute__(name)

    # No module replacement: `from shared import opts` retains the same object.
    Scoped._fq_scoped_attribute = current
    if attribute == "data":
        original_save = base.save

        def save(self, *args, **kwargs):
            # Even a script saving preferences during generation must not write
            # the reservation's old values over the user's current preferences.
            token = current.set(None)
            try:
                return original_save(self, *args, **kwargs)
            finally:
                current.reset(token)

        Scoped.save = save
    object.__setattr__(obj, "__class__", Scoped)
    return current


class JobSettings:
    def __init__(self, shared, main_entry, sd_models):
        self.shared = shared
        self.entry = main_entry
        self.models = sd_models
        self.options = scoped_attribute(shared.opts, "data")
        self.styles = scoped_attribute(shared.prompt_styles, "styles")
        self.lock = RLock()
        self.active_thread = None
        self.refresh = main_entry.refresh_model_loading_parameters

        @wraps(self.refresh)
        def refresh(**kwargs):
            with self.lock:
                if self.active_thread is not None and self.active_thread != get_ident():
                    # The UI selection/save is already updated. Defer only its
                    # global model-loading refresh until the current job ends.
                    return
                return self.refresh(**kwargs)

        main_entry.refresh_model_loading_parameters = refresh

    def capture(self, selection, overrides=None):
        checkpoint, modules, dtype = selection
        overrides = overrides or {}
        checkpoint = overrides.get("sd_model_checkpoint", checkpoint)
        modules = overrides.get("forge_additional_modules", modules)
        dtype = overrides.get("forge_unet_storage_dtype", dtype)
        data = deepcopy(self.shared.opts.data)
        info = self.models.checkpoint_aliases.get(checkpoint)
        if info is None:
            raise ValueError(f"Selected checkpoint not found: {checkpoint}")
        paths = []
        for name in modules or []:
            path = self.entry.module_list.get(Path(name.replace("\\", "/")).name)
            if path is None:
                raise ValueError(f"Selected VAE / text encoder not found: {name}")
            paths.append(path)
        if dtype not in self.entry.forge_unet_storage_dtype_options:
            raise ValueError(f"Unknown diffusion storage type: {dtype}")
        data.update(sd_model_checkpoint=info.name, forge_additional_modules=sorted(paths),
                    forge_unet_storage_dtype=dtype)
        return dict(options=data, styles=deepcopy(self.shared.prompt_styles.styles),
                    checkpoint_file=info.filename)

    def _refresh_if_needed(self, restoring=False):
        info = self.models.checkpoint_aliases.get(self.shared.opts.sd_model_checkpoint)
        if info is None:
            return  # Do not select a fallback for a removed UI selection.
        dtype, lora = self.entry.forge_unet_storage_dtype_options.get(
            self.shared.opts.forge_unet_storage_dtype, (None, False))
        expected = dict(checkpoint_info=info,
                        additional_modules=self.shared.opts.forge_additional_modules,
                        unet_storage_dtype=dtype)
        lora = lora or info.filename.lower().endswith(".gguf")
        if (self.models.model_data.forge_loading_parameters != expected
                or self.entry.dynamic_args.online_lora != lora):
            processing = self.entry.processing
            unload = processing.need_global_unload
            same_loaded = getattr(self.models.model_data, "forge_hash", None) == str(expected)
            same_lora = self.entry.dynamic_args.online_lora == lora
            self.refresh(disable_log=True)
            # Merely restoring the UI's loading request must not evict the
            # cached model on every queued image. Actual model differences are
            # still handled by Forge's forge_model_reload hash comparison.
            if restoring or (same_loaded and same_lora):
                processing.need_global_unload = unload

    @contextmanager
    def activate(self, snapshot):
        data = deepcopy(snapshot["options"])
        info = self.models.checkpoint_aliases.get(data["sd_model_checkpoint"])
        if (info is None or info.filename != snapshot["checkpoint_file"]
                or not Path(info.filename).is_file()):
            raise FileNotFoundError("Queued checkpoint is no longer available: " + snapshot["checkpoint_file"])
        for path in data["forge_additional_modules"]:
            if not Path(path).is_file():
                raise FileNotFoundError("Queued VAE / text encoder is no longer available: " + path)
        with self.lock:
            self.active_thread = get_ident()
            option_token = self.options.set(data)
            style_token = self.styles.set(deepcopy(snapshot["styles"]))
        try:
            with self.lock:
                self._refresh_if_needed()
            yield
        finally:
            with self.lock:
                self.styles.reset(style_token)
                self.options.reset(option_token)
                self.active_thread = None
                self._refresh_if_needed(restoring=True)


class ReForgeJobSettings:
    model_options = ("sd_model_checkpoint", "sd_vae", "sd_text_encoder", "fp8_storage")
    current_model_options = (
        "sd_model_checkpoint", "sd_vae", "sd_text_encoder", "sd_unet_dtype",
        "sd_text_encoder_dtype", "sd_vae_dtype", "sd_unet_device",
        "sd_text_encoder_device", "sd_vae_device",
    )

    def __init__(self, shared, sd_models, sd_vae, selection_keys, *, current_reforge=False):
        self.shared = shared
        self.models = sd_models
        self.vae = sd_vae
        self.selection_keys = selection_keys
        self.current_reforge = current_reforge
        if current_reforge:
            self.model_options = self.current_model_options
        self.options = scoped_attribute(shared.opts, "data")
        self.styles = scoped_attribute(shared.prompt_styles, "styles")

    def capture(self, selection, overrides=None):
        data = deepcopy(self.shared.opts.data)
        for name in (*self.model_options, "sd_vae_overrides_per_model_preferences"):
            data.setdefault(name, getattr(self.shared.opts, name))
        data.update(zip(self.selection_keys, selection, strict=True))
        for name in self.model_options:
            if name in (overrides or {}):
                data[name] = overrides[name]
        if self.current_reforge and isinstance(data["sd_text_encoder"], (list, tuple)):
            from modules import sd_text_encoder

            # The pinned DropdownMulti supplies a list; reForge stores a canonical string.
            data["sd_text_encoder"] = sd_text_encoder.from_ui_value(
                data["sd_text_encoder"], previous=self.shared.opts.sd_text_encoder,
            )
        checkpoint = data["sd_model_checkpoint"]
        info = self.models.checkpoint_aliases.get(checkpoint)
        if info is None:
            raise ValueError(f"Selected checkpoint not found: {checkpoint}")
        data["sd_model_checkpoint"] = info.title
        return dict(options=data, styles=deepcopy(self.shared.prompt_styles.styles),
                    checkpoint_file=info.filename)

    @contextmanager
    def activate(self, snapshot):
        live = self.shared.opts
        data = deepcopy(snapshot["options"])
        info = self.models.checkpoint_aliases.get(data["sd_model_checkpoint"])
        if (info is None or info.filename != snapshot["checkpoint_file"]
                or not Path(info.filename).is_file()):
            raise FileNotFoundError("Queued checkpoint is no longer available: " + snapshot["checkpoint_file"])
        queued_encoder = data["sd_text_encoder"]
        queued_vae = (data["sd_vae"], data["sd_vae_overrides_per_model_preferences"])
        live_vae = (live.sd_vae, live.sd_vae_overrides_per_model_preferences)
        custom_encoder = queued_encoder != live.sd_text_encoder
        custom_vae = queued_vae != live_vae
        def cached_unet_dtype_changed(checkpoint, requested):
            # Preserve the dev build's local precision fix, including when the
            # native loader defers cache checks for incomplete multi-TE selection.
            if not self.current_reforge:
                return False
            for model in self.models.model_data.loaded_sd_models:
                if model.filename == checkpoint.filename:
                    recorded = getattr(model, "weights_info", {}).get("selected")
                    return recorded is not None and recorded != requested
            return False

        reload_dtype = cached_unet_dtype_changed(info, data.get("sd_unet_dtype"))
        restore_live = self.current_reforge and (
            custom_vae or any(data[key] != getattr(live, key) for key in self.model_options)
        )
        option_token = self.options.set(data)
        style_token = self.styles.set(deepcopy(snapshot["styles"]))
        try:
            model = self.models.reload_model_weights(info=info, forced_reload=custom_encoder or reload_dtype)
            if model is None:
                raise RuntimeError(f"Could not load queued checkpoint: {info.title}")
            self.vae.reload_vae_weights(model)
            yield
        finally:
            self.styles.reset(style_token)
            self.options.reset(option_token)
            if restore_live:
                # Reload through reForge's normal model cache after leaving the
                # scoped options. Do not write the queued selection to settings.
                live_info = self.models.get_closet_checkpoint_match(live.sd_model_checkpoint)
                if live_info is not None:
                    restore_dtype = cached_unet_dtype_changed(live_info, live.sd_unet_dtype)
                    restored = self.models.reload_model_weights(
                        info=live_info, forced_reload=custom_encoder or restore_dtype,
                    )
                    if restored is not None:
                        self.vae.reload_vae_weights(restored)
            elif not self.current_reforge and (custom_encoder or custom_vae):
                model_data = self.models.model_data
                # A high-res pass can replace or evict the first-pass checkpoint.
                cached = next((model for model in model_data.loaded_sd_models if model.filename == info.filename), None)
                if cached is not None:
                    if custom_encoder:
                        self.models.reload_model_weights(info=info, forced_reload=True)
                    else:
                        model_data.set_sd_model(cached, already_loaded=True)
                        self.vae.reload_vae_weights(cached)


def install_job_settings(shared, main_entry, sd_models):
    # Retain one scope/refresh wrapper across Reload UI, including a draining job.
    if not hasattr(shared, "_forge_queue_job_settings"):
        shared._forge_queue_job_settings = JobSettings(shared, main_entry, sd_models)
    return shared._forge_queue_job_settings
