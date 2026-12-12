# Drawing PDF Optimiser

A free, open-source Windows app that shrinks architectural drawing-set PDFs on your own PC. Nothing is uploaded, and no account is required. Drawing PDF Optimiser is in private beta.

Made by [SpecRunner](https://specrunner.co.nz). Publisher: SpecRunner Limited.

## Presets

| Preset | What it does |
|--------|----------------|
| **High Quality** | Tidies vector linework and compresses the file. Images are left as they are. |
| **Balanced** (default) | High Quality plus a 0.01 mm grid snap, simpler dashed lines, and images above 375 ppi reduced to 300 ppi, including images that use masks. |
| **Smallest Size** | High Quality plus a 0.02 mm grid snap, images above 250 ppi reduced to 200 ppi (JPEG quality 85), and unused flat masks removed when it is safe to do so. |

Balanced and Smallest Size change the images themselves to get files smaller, which can soften fine detail in photos and scans. Choose High Quality if you want the images left exactly as they are. On the command line the same presets are named `good`, `better` and `best`.

In the desktop app the result is saved as `name-optimised.pdf` in your save folder, which starts as `Documents\Drawing PDF Optimiser\Optimised` and can be changed. The command line saves it next to the original. The original file is never overwritten. If a file with the same name is already in the save folder, the desktop app asks whether to overwrite it, keep both (the new one is named `name-optimised (2).pdf`) or cancel. If the same-named file is the original, the app automatically names the copy `name-optimised (2).pdf` rather than asking. The command line never overwrites existing files. If the result is not smaller, the original is kept. When checks are on, if the new file does not check out as a whole, the original is kept. When checks are on, if a page looks too different, or its text does not match, that page is left as the original in the new file, and the app lists those page numbers. If linework on a page cannot be processed, that linework is left as it is, and the app reports how many pages were skipped this way.

If a PDF needs a password to open, the app skips it and leaves the file unchanged. If a PDF is encrypted but does not need a password to open, the desktop app asks whether to continue for that file. The command line skips those files. If you skip, the original is not changed. If you continue, a new optimised file is written and the original is not changed. The new file keeps the same permission settings and is saved with AES-256 encryption.

When checks are on, for sets of 60 pages or fewer, every page is checked against the original. For larger sets, up to 120 pages are checked: a spread across the whole set that includes pages with text where a bounded scan finds them. Checking takes longer on big sets because each checked page is rendered and compared. How much longer depends on the set, the page size and how dense the linework is, so no single timing figure is typical. Each checked page also compares the ink of every one of its text runs: if text that is dark in the original has all but disappeared in the new file, even while the total pixel difference stays small, that page is left as the original. Only a page whose text runs go past the ink check's scan limit is recorded in the log as only partly ink-checked, and that page is also left as the original.

In prototype testing on 5 and 6 November 2026, a 96-sheet ArchiCAD set of about 33.1 MB came out about 38% smaller with High Quality, 48% smaller with Balanced and 50% smaller with Smallest Size. A second drawing set came out 23.8% smaller at the Smallest Size preset. These figures are prototype results from those test sets on those dates. They are not typical or guaranteed results, and your results will vary.

## How to use

1. Open Drawing PDF Optimiser.
2. Choose a preset: High Quality, Balanced (the default) or Smallest Size.
3. Drag one PDF onto the window, or click **Open PDF...** and choose a file.
4. Check the save folder, and click **Change...** if you want a different one. **Reset to default folder** takes you back to `Documents\Drawing PDF Optimiser\Optimised`. The app remembers your choice. The save folder can be a folder on this computer or a network folder, including a UNC path such as `\\server\share\folder`.
5. Click **Optimise**.

A progress bar shows the current step, including progress while linework is compressed. Next to it the app shows "Estimating" for the first few pages, then "About N min left" or "Less than 1 min left". This is a guide only. Click **Cancel** to stop. The original is left unchanged, and no output file is written.

**Skip checks (faster)** is off by default. Checks compare the optimised file with the original and look for problems. If you switch them off, the file is saved without them, so look over the optimised PDF before you use it. The app reminds you in the result.

The app keeps a running total of the measured size reduction from each completed run (the original file size minus the new file size), shown in MB, then in GB once the total passes 1,000 MB, with a **Reset** button. Running the same file again adds that run's reduction again. The total and your save folder are stored in a small settings file on your computer. Nothing is sent anywhere.

Each run also appends to a small local log file on your computer, at `%LOCALAPPDATA%\Drawing PDF Optimiser\Logs\drawing-pdf-optimiser.log` on Windows. A successful run adds one summary line with the date and time, the app version, the preset, whether checks were on, how many pages were checked out of the total, the file sizes before and after, how long the run took, and the file name only (never its folder). A failed run adds the step that stopped, the preset and version, and the full error details, and the message shown to you points at the log so you can find it. The log is kept to a small size on your computer, your user folder and any network folders are replaced with tokens in what is written, and nothing is sent anywhere.

## Quick start (developers)

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements-lock.txt
pip install -e ".[dev]"
python scripts/collect_licenses.py
python -m drawing_pdf_optimiser.gui
```

Command line:

```bash
python -m drawing_pdf_optimiser -p better plans.pdf
```

Library:

```python
from drawing_pdf_optimiser import optimise
result = optimise("plans.pdf", preset="better")
print(result.fallback_pages)
```

## Build the Windows app

```bash
python scripts/collect_licenses.py
pyinstaller packaging/drawing_pdf_optimiser.spec --noconfirm
```

Output: `dist/DrawingPDFOptimiser/DrawingPDFOptimiser.exe`. The PyInstaller output is unsigned and is not intended for public distribution until it is Store-signed or otherwise code-signed. See [docs/MSIX.md](docs/MSIX.md) for Microsoft Store MSIX layout notes. See [docs/export-cryptography.md](docs/export-cryptography.md) for the cryptography disclosure note.

## Tests

```bash
pytest -q
python scripts/licence_scan.py
```

On GitHub, pull requests and merges to `main` run the main test suite on Linux. To build and smoke the Windows app on a pull request, add the `windows-build` label or run the **CI** workflow by hand from Actions. Every merge to `main` runs the Windows PyInstaller build and frozen smokes (including the locked PDF smoke) and uploads the built app as an artifact. Tag pushes do the same.

Public claims are mapped to evidence in [docs/claims-evidence.md](docs/claims-evidence.md). Provenance records for bundled third-party binaries are in [docs/dependency-provenance.md](docs/dependency-provenance.md).

Optional public benchmarks: see [docs/BENCHMARKS.md](docs/BENCHMARKS.md). Download with `python scripts/download_benchmarks.py`, then `python scripts/run_acceptance.py`.

## Drawing PDF Optimiser Pro

SpecRunner plans a paid version for offices. This free app stays free and open source under the MIT licence.

## Contributing

Bug reports and ideas are welcome as GitHub issues. We're not taking outside pull requests yet. Before we do, contributors will need to sign a contributor agreement, because SpecRunner may also use this code in a paid version.

Fixes for bugs, security and compression come first. New features need a chat in an issue before any code. Out of scope: PDF editing, OCR, AI enhancement and cloud storage.

## Licence

MIT. See [LICENSE](LICENSE) and [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).