# Public benchmark PDFs (optional, not committed)

Five NSW Planning Portal drawing sets are available for optional manual acceptance checks (not run in GitHub CI). Download them with `python scripts/download_benchmarks.py` into `bench/` (gitignored).

## Revit exports (architectural)

| Save as | Application | Direct PDF URL |
|---------|-------------|----------------|
| `westmead-wceol-architectural.pdf` | P5-2025-54 | https://apps.planningportal.nsw.gov.au/prweb/PRRestService/DocMgmt/v1/PublicDocuments/DATA-WORKATTACH-FILE%20PEC-DPE-EP-WORK%20P5-2025-54!20250228T064306.981%20GMT |
| `richmond-river-hs-sitewide-architectural.pdf` | P5-2025-246 | https://apps.planningportal.nsw.gov.au/prweb/PRRestService/DocMgmt/v1/PublicDocuments/DATA-WORKATTACH-FILE%20PEC-DPE-EP-WORK%20P5-2025-246!20251224T013917.450%20GMT |
| `rouse-hill-hospital-architectural.pdf` | P5-2025-342 | https://apps.planningportal.nsw.gov.au/prweb/PRRestService/DocMgmt/v1/PublicDocuments/DATA-WORKATTACH-FILE%20PEC-DPE-EP-WORK%20P5-2025-342!20251016T225754.189%20GMT |

## AutoCAD Civil 3D exports

| Save as | Application | Direct PDF URL |
|---------|-------------|----------------|
| `corrimal-coke-works-civil-plans.pdf` | SSD-86131212 | https://majorprojects.planningportal.nsw.gov.au/prweb/PRRestService/mp/01/getContent?AttachRef=RFI-113395238%2120260520T232603.651+GMT |
| `ivanhoe-estate-concept-engineering-plans.pdf` | SSD-8707 | https://majorprojects.planningportal.nsw.gov.au/prweb/PRRestService/mp/01/getContent?AttachRef=EXH-1044%2120191104T060859.336+GMT |

After download, run `python scripts/run_acceptance.py` to compare output sizes to pinned targets in `docs/benchmark-targets.json` (about 1% tolerance).