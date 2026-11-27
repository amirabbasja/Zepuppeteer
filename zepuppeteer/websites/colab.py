"""Navigation and readiness checks for Google Colab's notebook editor."""

import asyncio
import json
import re
from urllib.parse import urlsplit

from ..models import NeedsAttention


DEFAULT_NOTEBOOK_URL = "https://colab.research.google.com/notebooks/intro.ipynb"


def validate_notebook_url(value: str) -> str:
    """Accept Colab HTTPS URLs, including Drive/GitHub paths and account queries."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("notebook_url must be a nonempty Google Colab HTTPS URL.")
    value = value.strip()
    try:
        url = urlsplit(value)
        valid = (url.scheme == "https" and url.hostname == "colab.research.google.com"
                 and url.port in (None, 443) and url.username is None and url.password is None)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("notebook_url must use https://colab.research.google.com without URL credentials.")
    return value


async def _handle_notebook_dialog(dialog) -> None:
    """Choose Leave for browser prompts about unfinished notebook work."""
    if dialog.type == "beforeunload":
        await dialog.accept()
    else:
        # Preserve Playwright's default handling for other native dialogs.
        await dialog.dismiss()


class ColabSite:
    def __init__(self, page, *, timeout_ms: int = 45_000):
        self.page = page
        self.timeout_ms = timeout_ms

    async def _read_cell_source(self, cell) -> str | None:
        """Activate a cell and read its full editor source, including Monaco models."""
        await cell.scroll_into_view_if_needed(timeout=self.timeout_ms)
        await cell.click(timeout=self.timeout_ms)
        return await cell.evaluate("""cell => {
            if (cell.querySelector('.monaco-editor')) {
                const editors = globalThis.monaco?.editor?.getEditors?.() || [];
                const editor = editors.find(editor => cell.contains(editor.getDomNode()));
                return editor?.getModel()?.getValue() ?? null;
            }
            const codeMirror = cell.querySelector('.CodeMirror')?.CodeMirror;
            if (codeMirror) return codeMirror.getValue();
            const input = cell.querySelector('textarea, [contenteditable="true"]');
            if (!input) return null;
            return input.tagName === 'TEXTAREA' ? input.value : input.innerText;
        }""")

    async def interrupt_execution(self, *, timeout_seconds: float = 60) -> None:
        """Interrupt notebook execution and wait for all running/queued cells to stop."""
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError

        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not 0 < timeout_seconds < float("inf")):
            raise ValueError("interrupt_timeout_seconds must be a finite positive number.")
        active = self.page.locator(
            ".cell.code colab-run-button .cell-execution.running, "
            ".cell.code colab-run-button .cell-execution.pending")
        await self._check_attention(check_dialogs=True)
        if await active.count():
            try:
                await self.page.get_by_role("menubar").get_by_text("Runtime", exact=True).click(
                    timeout=self.timeout_ms)
                await self.page.get_by_role("menuitem", name=re.compile(
                    r"^Interrupt execution(?:\s|$)", re.I,
                )).click(timeout=self.timeout_ms)
            except PlaywrightTimeoutError as error:
                raise NeedsAttention("Could not select Interrupt execution in Colab's Runtime menu.") from error
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            await self._check_attention(check_dialogs=True)
            if not await active.count():
                return
            await asyncio.sleep(0.25)
        raise NeedsAttention(
            f"Notebook execution did not stop within {timeout_seconds:g} seconds after interruption."
        )

    async def run_cleanup_cell(self, *, timeout_seconds: float = 300, allow_connecting: bool = False) -> str:
        """Run the unique code cell beginning with #cleanup and await its completion."""
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError

        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not 0 < timeout_seconds < float("inf")):
            raise ValueError("cleanup_timeout_seconds must be a finite positive number.")
        await self._check_attention(check_dialogs=True)
        matches = []
        for cell in await self.page.locator(".cell.code").all():
            source = await self._read_cell_source(cell)
            if source is None:
                raise NeedsAttention("Could not read a code cell's full source to identify the #cleanup cell.")
            if source.splitlines() and source.splitlines()[0].strip() == "#cleanup":
                matches.append(await cell.get_attribute("id"))
        if len(matches) != 1 or not matches[0]:
            raise NeedsAttention("The notebook must have exactly one code cell whose first line is #cleanup.")
        cell_id = matches[0]
        cell = self.page.locator(f".cell.code[id={json.dumps(cell_id)}]")
        if await cell.count() != 1:
            raise NeedsAttention("The #cleanup cell could not be uniquely identified.")
        active = self.page.locator(
            ".cell.code colab-run-button .cell-execution.running, "
            ".cell.code colab-run-button .cell-execution.pending")
        if await active.count():
            raise NeedsAttention("Notebook code is still running or queued; the #cleanup cell was not started.")
        # Only the stop task opts into tolerating Colab's stuck Connecting label.
        disconnected_states = "Connect|Reconnect|Restarting"
        if not allow_connecting:
            disconnected_states += "|Connecting|Reconnecting"
        disconnected = self.page.locator("colab-connect-button").get_by_role(
            "button", name=re.compile(rf"^(?:{disconnected_states})(?:\s|\.|$)", re.I),
        ).first
        if await disconnected.is_visible():
            raise NeedsAttention("The Colab runtime is not connected; the #cleanup cell was not started.")

        # Observe before clicking so even a fast cell that starts and finishes
        # between polls is distinguished from stale execution state and output.
        tracker = await cell.evaluate_handle("""cell => {
            const state = {started: false, observers: []};
            const watched = new Set();
            function scan(root) {
                if (root.querySelector('.cell-execution.running')) state.started = true;
                for (const node of root.querySelectorAll('*')) if (node.shadowRoot) watch(node.shadowRoot);
            }
            function watch(root) {
                if (watched.has(root)) return;
                watched.add(root);
                const observer = new MutationObserver(records => {
                    for (const record of records) {
                        if (record.type === 'attributes' && record.target.matches('.cell-execution') &&
                            (/\\brunning\\b/.test(record.oldValue || '') ||
                             record.target.matches('.running'))) state.started = true;
                        if (record.type === 'childList') {
                            for (const node of [...record.addedNodes, ...record.removedNodes]) {
                                if (node.nodeType === 1 &&
                                    (node.matches('.cell-execution.running') ||
                                     node.querySelector('.cell-execution.running'))) state.started = true;
                            }
                        }
                    }
                    scan(root);
                });
                observer.observe(root, {subtree: true, childList: true, attributes: true,
                    attributeFilter: ['class'], attributeOldValue: true});
                state.observers.push(observer);
                scan(root);
            }
            watch(cell);
            return state;
        }""")
        try:
            await cell.scroll_into_view_if_needed(timeout=self.timeout_ms)
            try:
                await cell.locator("colab-run-button").click(timeout=self.timeout_ms)
            except PlaywrightTimeoutError as error:
                raise NeedsAttention("Could not click the #cleanup cell's run button.") from error
            deadline = asyncio.get_running_loop().time() + timeout_seconds
            while asyncio.get_running_loop().time() < deadline:
                await self._check_attention(check_dialogs=True)
                if await disconnected.is_visible():
                    raise NeedsAttention("The runtime disconnected before #cleanup completion could be verified.")
                if await tracker.evaluate("state => state.started") and not await active.count():
                    if await cell.locator(
                        "colab-run-button .cell-execution.error, colab-run-button .cell-execution.failed, "
                        "colab-run-button .cell-execution.cancelled, colab-run-button .cell-execution.interrupted, "
                        ".output_error, .output-error",
                    ).count():
                        raise NeedsAttention("The #cleanup cell failed or was interrupted; runtime shutdown was cancelled.")
                    return cell_id
                await asyncio.sleep(0.25)
            raise NeedsAttention(
                f"The #cleanup cell did not finish executing within {timeout_seconds:g} seconds."
            )
        finally:
            try:
                await tracker.evaluate("state => state.observers.forEach(observer => observer.disconnect())")
            except PlaywrightError:
                pass  # A closed page must not replace the original failure or cancellation.
            try:
                await tracker.dispose()
            except PlaywrightError:
                pass

    async def stop_runtime(self, *, timeout_seconds: float = 60) -> bool:
        """Disconnect and delete the runtime; False means the command is disabled."""
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError

        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not 0 < timeout_seconds < float("inf")):
            raise ValueError("stop_timeout_seconds must be a finite positive number.")
        try:
            await self._check_attention(check_dialogs=True)
            await self.page.get_by_role("menubar").get_by_text("Runtime", exact=True).click(
                timeout=self.timeout_ms)
            command = self.page.get_by_role("menuitem", name=re.compile(
                r"^Disconnect and delete runtime(?:\s|\u2026|\.{3}|$)", re.I,
            )).first
            await command.wait_for(state="visible", timeout=self.timeout_ms)
            if not await command.is_enabled():
                await self.page.keyboard.press("Escape")
                return False
            await command.click(timeout=self.timeout_ms)

            # Colab also describes runtime deletion as a reset in this dialog.
            confirmation_text = re.compile(
                r"disconnect[\s\S]*(?:delete|runtime)|delete[\s\S]*runtime"
                r"|are\s+you\s+sure\s+you\s+want\s+to\s+reset\s+this\s+runtime\?", re.I,
            )
            # Material dialogs keep their text and buttons in slotted light DOM,
            # outside the native alertdialog in their shadow root. Search the
            # open host so both the message and its Yes button are reachable.
            dialogs = self.page.locator('md-dialog[open], dialog[open], [role="dialog"], [role="alertdialog"]')
            confirmation = dialogs.filter(has_text=confirmation_text).first
            confirm_button = confirmation.get_by_role("button", name=re.compile(
                r"^(?:Disconnect and delete(?: runtime)?|Delete(?: runtime)?|Disconnect|Yes|OK)$", re.I,
            )).first
            unexpected_dialog = dialogs.filter(has_not_text=confirmation_text).filter(visible=True).first
            disconnected = self.page.locator("colab-connect-button").get_by_role(
                "button", name=re.compile(r"^(?:Connect|Reconnect)(?:\s|$)", re.I),
            ).first
            # Give the command's optional confirmation time to render even if
            # the toolbar was already disconnected before the stop request.
            try:
                await confirm_button.wait_for(state="visible", timeout=min(self.timeout_ms, 1000))
            except PlaywrightTimeoutError:
                pass
            deadline = asyncio.get_running_loop().time() + timeout_seconds
            while asyncio.get_running_loop().time() < deadline:
                if await confirm_button.is_visible():
                    await confirm_button.click(timeout=self.timeout_ms)
                    await confirm_button.wait_for(state="hidden", timeout=self.timeout_ms)
                await self._check_attention()
                if await unexpected_dialog.is_visible():
                    raise NeedsAttention("Colab is showing a dialog unrelated to runtime shutdown.")
                if await disconnected.is_visible():
                    return True
                await asyncio.sleep(0.25)
        except PlaywrightTimeoutError as error:
            raise NeedsAttention(
                "Could not select or confirm Disconnect and delete runtime. "
                "Inspect the Runtime menu and any blocking dialog."
            ) from error
        raise NeedsAttention(
            f"Colab runtime did not disconnect within {timeout_seconds:g} seconds after the stop request."
        )

    async def run_all_and_wait_for_last_cell(self, *, timeout_seconds: float = 300) -> str:
        """Click Run all once and await the last code cell outside #cleanup."""
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError

        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not 0 < timeout_seconds < float("inf")):
            raise ValueError("job_start_timeout_seconds must be a finite positive number.")
        cells = self.page.locator(".cell.code")
        if not await cells.count():
            raise NeedsAttention("The notebook has no rendered code cells to run.")
        # Avoid restarting work that is already executing or queued.
        if await cells.locator("colab-run-button .cell-execution.running, "
                               "colab-run-button .cell-execution.pending").count():
            raise NeedsAttention("The notebook already has running or queued cells; inspect the existing job before Run all.")
        # A trailing cleanup cell stays queued behind long-running training.
        # Use the last non-cleanup cell as evidence that the job has started.
        for candidate in reversed(await cells.all()):
            source = await self._read_cell_source(candidate)
            if source is None:
                raise NeedsAttention("Could not read a code cell's full source to identify the startup target.")
            if source.splitlines() and source.splitlines()[0].strip() == "#cleanup":
                continue
            last_cell = candidate
            break
        else:
            raise NeedsAttention("The notebook has no code cells outside #cleanup to start.")
        cell_id = await last_cell.get_attribute("id")
        try:
            await self.page.get_by_role("button", name=re.compile(r"^Run all(?:\s|$)", re.I)).click(
                timeout=self.timeout_ms)
        except PlaywrightTimeoutError as error:
            await self._check_attention(check_dialogs=True)
            raise NeedsAttention("Could not click Colab's Run all button; inspect the notebook controls.") from error

        deadline = asyncio.get_running_loop().time() + timeout_seconds
        running = last_cell.locator("colab-run-button .cell-execution.running")
        while asyncio.get_running_loop().time() < deadline:
            await self._check_attention(check_dialogs=True)
            if cell_id and await last_cell.get_attribute("id") != cell_id:
                raise NeedsAttention("The last code cell changed after Run all; inspect the notebook before retrying.")
            # The pending/queued marker and saved output do not prove execution.
            if await running.count():
                return cell_id or "last-code-cell"
            await asyncio.sleep(0.25)
        raise NeedsAttention(
            f"The last code cell did not start executing within {timeout_seconds:g} seconds after Run all. "
            "Inspect earlier cells for errors, long-running setup, or input requests."
        )

    async def _check_attention(self, *, check_dialogs=False) -> None:
        host = urlsplit(self.page.url).hostname
        if host in {"accounts.google.com", "consent.google.com"}:
            raise NeedsAttention("Colab requires Google sign-in or consent. Complete it manually in this profile, then retry.")
        if host != "colab.research.google.com":
            raise RuntimeError(f"Colab redirected to an unexpected website: {self.page.url}")
        # Public notebooks have a normal Sign in link; its presence is not an error.
        # Restrict text checks to dialogs so notebook contents cannot trigger them.
        permission = self.page.get_by_role("dialog").filter(has_text=re.compile(
            r"you need access|request access|access denied|permission denied|sign in to continue", re.I)).first
        if await permission.is_visible():
            raise NeedsAttention("This profile needs sign-in or permission to view the Colab notebook.")
        load_error = self.page.get_by_role("dialog").filter(has_text=re.compile(
            r"could not load notebook|unable to load notebook|notebook not found", re.I)).first
        if await load_error.is_visible():
            raise RuntimeError("Colab could not load the notebook; inspect the failure screenshot for details.")
        if check_dialogs and await self.page.get_by_role("dialog").first.is_visible():
            raise NeedsAttention("Colab is showing a dialog. Inspect the screenshot and complete it manually in this profile.")

    async def _wait_for_editor(self) -> None:
        from playwright.async_api import expect

        # Structural roles are independent of the account's UI language. A title
        # containing the notebook name distinguishes the loaded editor from its shell.
        await self.page.get_by_role("menubar").wait_for(state="visible", timeout=self.timeout_ms)
        await self.page.get_by_role("main").wait_for(state="visible", timeout=self.timeout_ms)
        await expect(self.page).to_have_title(re.compile(r"\S.* - Colab$"), timeout=self.timeout_ms)

    async def open_notebook(self, notebook_url: str) -> dict[str, str]:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError

        notebook_url = validate_notebook_url(notebook_url)
        # Shared by start_runtime, runtime_keep_alive, and stop_runtime. Keep
        # one handler even if the same notebook tab is opened again.
        self.page.remove_listener("dialog", _handle_notebook_dialog)
        self.page.on("dialog", _handle_notebook_dialog)
        try:
            response = await self.page.goto(notebook_url, wait_until="domcontentloaded", timeout=self.timeout_ms)
        except PlaywrightError:
            # An interrupted/slow sign-in navigation is still a manual prerequisite.
            if urlsplit(self.page.url).hostname in {"accounts.google.com", "consent.google.com"}:
                await self._check_attention()
            raise
        await self._check_attention()
        if response is not None:
            if response.status in (401, 403):
                raise NeedsAttention(f"Colab returned HTTP {response.status}; check this profile's notebook access.")
            if response.status >= 400:
                raise RuntimeError(f"Colab returned HTTP {response.status} while opening the notebook.")
        try:
            # One readiness budget, rather than a fresh timeout for each locator.
            await asyncio.wait_for(self._wait_for_editor(), timeout=self.timeout_ms / 1000)
        except (asyncio.TimeoutError, PlaywrightTimeoutError, AssertionError) as error:
            await self._check_attention(check_dialogs=True)
            raise RuntimeError("The Colab notebook editor did not become ready; inspect the failure evidence.") from error
        await self._check_attention(check_dialogs=True)
        return {"notebook_url": self.page.url, "title": await self.page.title()}
