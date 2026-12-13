# Forge Neo Generation Queue

[日本語 README](README.ja.md)

Queue **txt2img** jobs with the existing **Generate** button in **Forge Neo** or **reForge**. Prepare and submit the next prompt while the current job is running.

- One click adds one job; jobs run sequentially through Forge's existing pipeline.
- Generate turns **dark green during generation**, then returns to its normal color.
- A queue submission immediately shows **Sending…** (blue while no job is running). Once WebUI settings are available, Generate submits without waiting for the first queue-status reply. Each click submits once; generation submissions are never automatically resent.
- A single line shows **Generating · Remaining: N**, including the current job and all waiting jobs. Its blue background fills from left to right with the current job's progress, even while details are closed. Details show only these unfinished jobs; completed and cancelled jobs disappear.
- When no jobs remain, the count disappears. Recent generation errors are available in the details.
- Click the count to view details and cancel individual jobs. The popup does not push the page down.
- Optional Quicksettings toggle. **OFF by default.**
- Japanese for Japanese WebUI locales; English for English, unset/`None`, and other locales. Browser/OS language is not used.

## Installation

Choose either method below. **Install from URL does not require the extension to be listed in the Available index.** Install only one copy.

### Install from URL

1. Open **Extensions → Install from URL** in your WebUI.
2. Enter `https://github.com/ukr8b3g-cmyk/Forge-Neo-Generation-Queue.git` and click **Install**.
3. Restart the WebUI with your usual launcher and reload the browser.

### Git clone

Git is required. Open a terminal in your **Forge Neo or reForge installation folder** and run:

```sh
git clone https://github.com/ukr8b3g-cmyk/Forge-Neo-Generation-Queue.git extensions/Forge-Neo-Generation-Queue
```

Restart the WebUI with your usual launcher and reload the browser. No additional Python packages are required. Do not clone a second copy if the extension is already installed.

## Update

After the queue has finished, stop the WebUI. From its **installation folder**, run:

```sh
git -C extensions/Forge-Neo-Generation-Queue pull --ff-only
```

Restart the WebUI and reload the browser. If Git reports local changes or diverging history, preserve those changes and resolve them before updating; do not force a reset.

If colors, spacing, or labels still look old, restart the WebUI after the queue is empty, then use **Ctrl+F5** to reload without the browser cache. An ordinary page refresh can retain older CSS or JavaScript. Reloading only the browser does not apply Python changes.

These commands require a Git clone. A ZIP or manually copied installation without a `.git` directory cannot use `git pull`. Move that copy outside `extensions` as a backup, then use the installation command above. Keep only one enabled copy.

## Enable the queue

Open **Settings → Generation Queue**, check **Enable generation queue (txt2img)**, then click **Apply settings**.

![Generation Queue in the Settings sidebar](docs/images/settings-category.png)

The category appears alongside other extension settings. You can enable the queue here without adding it to Quicksettings.

## Add the toggle to Quicksettings

1. Open **Settings → User interface → Quicksettings List**. Searching Settings for `Quicksettings` also works.
2. Add **`forge_generation_queue_enabled`**. Keep your existing entries.
3. Click **Apply settings**, then **Reload UI**. Empty the queue before reloading the UI.
4. **Enable generation queue (txt2img)** now appears as a checkbox at the top of WebUI.

![Add forge_generation_queue_enabled to Quicksettings List](docs/images/quicksettings-list.png)

The screenshot shows the exact option to add. Other entries, such as Clip Skip, can stay as they are. Registration is manual; toggling the checkbox afterward does not require a restart.

## Generate and cancel

| Idle | Generating |
| --- | --- |
| ![Idle Generate button and empty queue](docs/images/queue-idle.png) | ![Green Generate button with four remaining jobs](docs/images/queue-running.png) |

The orange button is idle. **Connecting… / Sending…** use a blue button while no job is running; green means the server reports a running job. **Remaining** includes the running job: three accepted clicks mean three jobs until one finishes or is cancelled.

**Sending…** is brief local feedback, not confirmation that a job has been accepted. It is cleared when a newer server job appears or after five seconds; the remaining count always comes from accepted jobs. Gradio's page-load event starts status monitoring, with one early check after submission and no overlapping status requests. If that early check falls during another request, the client retains one follow-up and runs it after the response; multiple pending early checks are combined. When the enabled queue is idle, status checks run about every five seconds. Submitting a job requests an early check. While your jobs are active, the next check waits for a queue update so the gallery receives completed results as they arrive. **Connecting…** means the first status reply has not arrived; it does not block Generate once settings are known.

If WebUI settings themselves are still loading, the click keeps its captured inputs for up to 10 seconds and submits once those settings arrive. An expired click is not sent later. If a status request times out, reload the same tab to reconnect; accepted jobs may still be running, so do not assume that a missing response means the job was rejected. Model loading and GPU generation still take their normal time.

![Five remaining jobs, with the running job's interrupt button highlighted red on hover](docs/images/queue-details.png)

The expanded view shows **Generating · Remaining: 5**: **one running job and four waiting jobs**. The five rows match the remaining count. Completed and cancelled jobs are removed from this list. The running row has a **dark navy background, soft white text, and a blue line on the left**. Generate remains green. Hovering an enabled **×** turns it **red with white text**. In this capture, its tooltip explains that clicking it interrupts the current generation and continues with the next job.

The **Generating · Remaining** heading and the running row both have a **blue fill that grows from left to right with progress**. The heading shows it even while details are closed, retains its compact 22px height, and still opens details when clicked. Both displays share Forge's existing progress notifications without additional polling and reset for each job. The fill shows the current job's approximate progress; Remaining is the number of unfinished jobs. It is not a percentage of the entire queue or of elapsed time, and may stay still during model loading or image saving. The screenshot above predates the progress fill. No percentage label or extra row is added.

The expanded queue screenshot was provided by the user from WebUI. The two idle/generating examples above it were rendered from the extension's current JavaScript and CSS with sample jobs in an isolated browser.

1. Set the prompt and generation inputs, then click **Generate**.
2. While it runs, prepare the next inputs and click **Generate** again. Confirm the inputs have reached WebUI and the remaining count increases.
3. Jobs run in acceptance order. Batch Count and Batch Size are part of each job.
4. Click the count for details. **×** on a pending job cancels that job. **×** on the running job requests interruption; the next job starts after interruption finishes.
5. If a job fails, open the details to read its error. The next job starts automatically. To retry the failed job after correcting the cause, submit it again with **Generate**.

### Cancel or interrupt with ×

While a job is running, click **×** at the right edge of **Generate** to interrupt that job. The next reservation starts when the interruption finishes. Click **Generate** to add another job, even while the queue is running. You can also cancel individual jobs in the details below.

1. Click **Remaining: N** below Generate to open the details.
2. Find the job you want to stop.
3. Click its **×**: on **Pending / Waiting to start**, it removes that reservation; on **Generating**, it requests interruption of the current generation.
4. Interruption waits for Forge's next interruptible point. Other accepted jobs remain queued and continue afterward. To stop those too, cancel their rows individually.

Turning the queue **OFF does not cancel accepted jobs**. Use the row buttons to stop them.

The details popup has a dark background at **100% opacity (no transparency)**. Underlying controls do not show through.

The limit is **32 running and pending jobs combined**, across the instance. Turning the queue **OFF** stops new queue submissions and lets accepted jobs finish. The count and cancellation controls remain available until it drains.

## Scope and limitations

### Connection recovery after idle

Failed status requests show **Reconnecting…** and retry with backoff from 1.5 seconds up to 15 seconds. Status connection errors no longer block manual Generate. Requests still in flight are allowed to finish without overlap. Only status requests are retried; generation requests are never replayed automatically. If Forge or the network is unavailable, wait for it to recover; a click alone does not confirm that a job was accepted.

After updating, let accepted jobs finish, restart the WebUI, and refresh the browser with **Ctrl+F5**.

- **txt2img only.** img2img, standalone Hires, API generation, and other extensions' buttons retain their original entry points.
- **Generate forever** is not combined with queue mode; txt2img auto-repeat is stopped while the queue is enabled.
- An ordinary reload of the same browser tab reconnects. Closing the tab does not cancel accepted jobs. Ownership does not transfer to another tab/browser.
- Queues are in memory. **Restarting Forge, Reload UI, or Reload script bodies does not preserve pending jobs.** Empty the queue first.
- The existing gallery shows the latest completed result. Image saving follows Forge's settings; this is not a separate image-history browser.
- Each client's latest result is retained until that tab acknowledges it, for up to **30 minutes** after completion when it has no unfinished jobs. At most **32 clients** may hold active work or unacknowledged results combined. New clients receive a warning if those slots are full; reconnect the previous tabs or wait for their results to expire. Accepted jobs' delivery slots are reserved, and another client's completion does not evict an unacknowledged result. A newer result for the same client still replaces its older result.

### What each queued job keeps

Each accepted job keeps its generation inputs, checkpoint selection, VAE / text encoder settings, model precision, shared option values, and style definitions. After the queue shows the job, you can change the prompt, dimensions, sampler, Hires settings, or model for the next submission. For example, jobs accepted with model A still use A after you select B. Explicit per-job overrides keep their usual precedence.

- **Seed.** A specific Seed value is saved with the job. If you submit with `-1`, the job keeps the random Seed setting and draws the actual number during generation. The same applies to the variation seed.
- **Dynamic Prompts.** Controls sent with Generate, including the on/off toggle and **Unlink seed from prompt**, are saved along with the prompt template. A template such as `{sunny|rainy}` or `__weather__` is expanded when the job runs. Editing a wildcard file before expansion can change the result even with a fixed Seed. With **Unlink seed from prompt** enabled, random prompt selection is independent of the image Seed.
- **Model and LoRA files.** The job keeps the model selection and any LoRA tags and strengths in the prompt. Forge resolves and loads the referenced files during generation. Replacing a file at the same path can affect a job when Forge loads it. If the queued checkpoint is missing, that job fails and later jobs continue. In Forge Neo, the same applies to missing VAE or text encoder files selected in the main model controls. The failed job shows an error and has no Resume action.
- **Other extensions.** Inputs sent with Generate, settings stored in Forge's shared options, and text inserted into the outgoing prompt are saved. For example, text already appended by Prompt Effect or Background Prompter remains in the queued prompt if you turn that extension off afterward. If an extension reads its own settings file or shared state during generation, it uses the values available at that point.

## Compatibility and verification

Version **0.3.0** was tested with these WebUI event interfaces:

- **Forge Neo / Forge Neo 2** (host 3c872320, Gradio 4.40.0): isolated queue integration without a GPU.
- **reForge main / dev** (host 19e62237, Gradio 6.33.0): isolated queue integration. The maintainer also ran GPU generation on main before the dev precision-cache fix was integrated.
- **reForge** `739b2e1d` with Gradio **3.41.2**. Changes on the Settings tab take effect for new reservations after **Apply settings**.

If the txt2img event contract differs, the extension logs a warning and leaves the native Generate event unchanged.

Forge's source files are not edited. Its existing txt2img generation pipeline and GPU lock are used. Automated checks cover ordering, cancellation, input copies, locale selection, Gradio integration, and compact UI behavior. Isolated browser generation uses a CPU simulation and **does not establish real Forge/GPU acceptance**. Settings and expanded queue screenshots are user-supplied WebUI captures; the idle/generating examples use sample jobs. See [testing notes](TESTING.md).

## Disable

Remove the Quicksettings entry if added, disable the extension under **Extensions**, and restart the WebUI. Existing workflows and generation settings are not rewritten.

## Project information

- [Changelog](CHANGELOG.md)
- [Bug reports and contributions](CONTRIBUTING.md) — English and Japanese welcome.
- [Testing and validation scope](TESTING.md)

## License

[MIT License](LICENSE). Copyright (c) 2026 ukr8b3g-cmyk.
Forge Neo and other third-party projects retain their own licenses.
