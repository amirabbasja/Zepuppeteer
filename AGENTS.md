# Repository rules

# When changing README.md
- It should have a list of all viable commands in this repo, with a one-liner explaination.

# When making any changes
-Rememeber that no --headless sessions are allowed. Only use normal browsers without any web drivers. Open, click read like a human does, without any webdrivers or javascript codes.

- Explicit Colab exception: keep the existing Playwright implementation in `zepuppeteer/tasks/colab_driver/` and name its workflows `colab_driver*`.
- `zepuppeteer/tasks/colab_human/` must launch normal Camoufox and use only screenshots, visual reasoning, and OS mouse/keyboard input. No browser drivers, DOM inspection, debugging connections, or injected JavaScript.
- Identify Colab cells by the first nonblank source line: `#config`, `#training-<number>`, and `#cleanup`.
- Human mode uses local screenshot OCR for text and user-provided cropped images for buttons/status indicators. Do not require an external vision-model API or send screenshots to an inference service.
