# Security policy

## Supported versions

| Version | Supported |
| --------| ---------- |
| 1.0.x | Yes |

## Reporting a vulnerability

Email security issues to SpecRunner through the contact details on [specrunner.co.nz](https://specrunner.co.nz). Do not open public issues for security problems.

## Design notes

- Processing is local. PDFs are not uploaded by this app.
- Dependencies are pinned in `requirements-lock.txt` for reproducible CI builds.
- Visual checks render in an isolated child process with a timeout and a pixel budget.
- Benchmark downloads are limited to NSW Planning Portal hosts listed in `scripts/download_benchmarks.py`.