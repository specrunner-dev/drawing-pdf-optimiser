# MSIX packaging notes (Microsoft Store)

Drawing PDF Optimiser v1 is built with PyInstaller on Windows. These steps prepare an MSIX layout for Store submission.

## Prerequisites

- Windows 11 SDK (includes `makeappx.exe` and Windows App Certification Kit)
- Partner Center developer account (free registration; ID verification)
- PyInstaller output in `dist/DrawingPDFOptimiser/`

## Layout

1. Copy the PyInstaller folder to `msix/layout/DrawingPDFOptimiser/`.
2. Licence files are already in the PyInstaller output (`THIRD-PARTY-NOTICES.md`, `LICENSE`, and `licenses/`). Do not copy them by hand unless you built without running `python scripts/collect_licenses.py` first.
3. Create `AppxManifest.xml` with DisplayName `Drawing PDF Optimiser`, PublisherDisplayName `SpecRunner Limited`, and description `Shrink architectural drawing-set PDFs on your PC. No uploads.`
4. Map the install folder as a full-trust desktop app (`runFullTrust` extension).

## Build package

```powershell
makeappx pack /d msix\layout /p DrawingPDFOptimiser.msix
```

Test locally with WACK before submission.

## Partner Center licence terms

Before you submit to the Microsoft Store, set **custom licence terms** in Microsoft Partner Center for Drawing PDF Optimiser. Do not rely on Microsoft's default **Standard Application License Terms**, which restrict reverse engineering and do not match this app's MIT licence. Paste or upload the MIT licence text from the repository `LICENSE` file (or equivalent wording your legal adviser approves) so Store users see terms that align with the shipped software.

Unsigned builds are not intended for public distribution until they are Store-signed or otherwise code-signed. Prefer the Store build when it is available.