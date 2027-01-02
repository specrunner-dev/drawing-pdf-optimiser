# Third-party notices: Drawing PDF Optimiser 1.1.0b2

Copyright (c) 2026-2027 SpecRunner Limited. Drawing PDF Optimiser is MIT-licensed (see LICENSE).
It includes the components below, each under its own licence. Full licence texts are in the
`licenses` folder next to this file in the installed app.

This software is based in part on the work of the Independent JPEG Group.

Portions of this software are copyright The FreeType Project (www.freetype.org). All rights reserved.

## Source code offers and pointers

- pikepdf 10.18.3 (MPL-2.0): https://github.com/pikepdf/pikepdf/tree/v10.18.3 and https://pypi.org/project/pikepdf/10.18.3/
- Drawing PDF Optimiser source: https://github.com/specrunner-dev/drawing-pdf-optimiser

## Runtime

| Component | Version | Licence | Notes |
|-----------|---------|---------|-------|
| Python | 3.12.x | PSF-2.0 | Includes expat, libffi, OpenSSL, zlib, bzip2, xz |
| Tcl/Tk | 8.6.x | TCL | GUI toolkit (bundled with CPython on Windows) |
| Microsoft Visual C++ runtime | 14.x | Microsoft Distributable Code | msvcp140, vcruntime140 |
| packaging | 26.x | Apache-2.0 OR BSD-2-Clause | Used by pikepdf |

## PDF engine (pikepdf)

| Component | Licence | Notes |
|-----------|---------|-------|
| pikepdf 10.18.3 | MPL-2.0 | |
| qpdf 12.x | Apache-2.0 | NOTICE includes sphlib MIT |
| OpenSSL 3.6.0 (static in qpdf) | Apache-2.0 | |
| zlib 1.3.2 (static in qpdf) | Zlib | |
| libjpeg-turbo 3.2.0 (static in qpdf) | IJG AND BSD-3-Clause AND Zlib | |

## Rendering (pypdfium2)

| Component | Licence | Notes |
|-----------|---------|-------|
| pypdfium2 5.15.2 | Apache-2.0 OR BSD-3-Clause | |
| PDFium | BSD-3-Clause | Copyright 2014 The PDFium Authors |
| abseil-cpp | Apache-2.0 | Linked into PDFium |
| libc++ (LLVM) | Apache-2.0 WITH LLVM-exception | |
| AGG, FreeType, ICU, lcms2, libjpeg-turbo, OpenJPEG, libpng, LibTIFF, zlib | per PDFium build | See the licence files in the licenses folder |

## Images

| Component | Licence | Notes |
|-----------|---------|-------|
| Pillow 13.0.0 | MIT-CMU | AVIF and font plugins are not included |
| libjpeg-turbo, libpng, LibTIFF, zlib-ng, xz, OpenJPEG, lcms2 | per Pillow build | |

## Maths

| Component | Licence | Notes |
|-----------|---------|-------|
| numpy 2.4.6 | BSD-3-Clause | |
| OpenBLAS | BSD-3-Clause | |
| LAPACK | BSD-3-Clause-Open-MPI | |
| libgfortran (GCC runtime) | GPL-3.0-or-later WITH GCC-exception-3.1 | Exception permits runtime linking; GPL text ships |

## Drag and drop

| Component | Licence | Notes |
|-----------|---------|-------|
| tkinterdnd2 0.7.0 | MIT | Drop-target helper (Philippe Gagne and contributors; https://github.com/Eliav2/tkinterdnd2). PyPI: https://pypi.org/project/tkinterdnd2/0.7.0/ |
| tkdnd 2.10.3 | Tcl/Tk-style permissive licence (license.terms) | Drop support by George Petasis (https://github.com/petasis/tkdnd), bundled in tkinterdnd2. Only the matching Windows build is shipped in the app. |

## Compression

| Component | Licence | Notes |
|-----------|---------|-------|
| deflate 0.9.0 (binding) | MIT (Dan Watson) | |
| libdeflate | MIT (Eric Biggers) | Statically linked into the deflate extension |

## Optional speed-up (Windows x64)

Used on some Windows x64 builds to speed up parts of the work. Licence texts are in the licenses folder under `extra/rust`. If this component is not present, the app still works as usual.

| Component | Licence | Notes |
|-----------|---------|-------|
| dpo_rust 0.1.0 (this project) | MIT | Optional; the app still works if it is not present |
| blake2 0.10.6 | MIT OR Apache-2.0 | |
| block-buffer 0.10.4 | MIT OR Apache-2.0 | |
| cfg-if 1.0.5 | MIT OR Apache-2.0 | |
| crc32fast 1.5.6 | MIT OR Apache-2.0 | |
| crypto-common 0.1.7 | MIT OR Apache-2.0 | |
| digest 0.10.7 | MIT OR Apache-2.0 | |
| generic-array 0.14.7 | MIT | |
| libc 0.2.191 | MIT OR Apache-2.0 | |
| once_cell 1.21.4 | MIT OR Apache-2.0 | |
| pyo3 0.30.1 | MIT OR Apache-2.0 | |
| pyo3-ffi 0.30.1 | MIT OR Apache-2.0 | |
| subtle 2.6.1 | BSD-3-Clause | |
| typenum 1.20.1 | MIT OR Apache-2.0 | |

## Windows packaging

| Component | Licence | Notes |
|-----------|---------|-------|
| PyInstaller 6.22.3 | GPL-2.0-or-later WITH Bootloader exception | Used unmodified; the exception applies to the bundled app output. The GPL licence text is included in the licenses folder. |

Application code is not GPL, LGPL or AGPL except libgfortran under the GCC Runtime Library Exception.

Not included: Poppler, MuPDF, Ghostscript, Nuitka and lxml.