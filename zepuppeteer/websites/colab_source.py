"""Read Colab's full editor models through Camoufox's page-world API."""


async def activate_cell_editor(cell, *, timeout_ms):
    # Clicking a whole cell can hit its run button with Firefox's layout.
    # Activate only the editor while reading source; running remains explicit.
    editor = cell.locator('.monaco-editor, .CodeMirror, textarea, [contenteditable="true"]').first
    if await editor.count():
        await editor.click(timeout=timeout_ms)


async def read_cell_source(page, cell):
    # Camoufox isolates locator.evaluate from page-defined Monaco/CodeMirror
    # objects. Main-world calls accept JSON, not Playwright element handles.
    identity = await cell.evaluate("""cell => ({
        index: [...document.querySelectorAll('.cell.code')].indexOf(cell), id: cell.id
    })""")
    return await page.evaluate("""mw:({index, id}) => {
        const cell = document.querySelectorAll('.cell.code')[index];
        if (!cell || cell.id !== id) return null;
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
    }""", identity)
