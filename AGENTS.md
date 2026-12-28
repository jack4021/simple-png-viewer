# AGENTS.md

## Commands

Requires Python 3.9+, Tkinter, Pillow, and PyYAML.

```sh
python -m pip install pillow pyyaml
python -m unittest discover -s tests -v
```

Run one test from the repository root with its full dotted name, for example:

```sh
python -m unittest tests.test_viewer.ImageLoadingTests.test_gray16_is_reduced_to_8_bit -v
```

There is no build, lint, formatter, or packaging configuration. For GUI changes, also smoke-test manually with `python viewer.py path/to/image.png`; the unittest suite imports application code directly, needs no display, and does not create a Tk window.

## Code map and constraints

- `viewer.py` is the desktop app: `main()` handles CLI/config/Tk startup, module-level functions implement path/config/image logic, and `PngViewer` owns the GUI and Tk callbacks.
- `web_viewer.py` is the separate browser/phone viewer. It reuses path/config helpers from `viewer.py`, requires the PIN from `web.pin`, and saves its chosen port in the ignored `web_viewer.json` state file. Its HTML/CSS/JS is embedded in the file with no build step.
- `config.yaml` is ignored, user-local mutable state; menu actions and web PIN generation rewrite it. Do not overwrite it or use it as a test fixture. Pass temporary paths to `load_config()` / `save_config()` instead.
- When changing settings, keep `default_config()`, `load_config()` validation, and `config.example.yaml` synchronized. Config saving intentionally preserves unknown keys. `web.pin` must be 4-12 quoted digits, or empty to let the web viewer generate and save one.
- `load_png_with_metadata()` has special handling for 16-bit grayscale and transparency; do not replace it with a direct RGB conversion. Its edge cases are covered in `tests/test_viewer.py`.
