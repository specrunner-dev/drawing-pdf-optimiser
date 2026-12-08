# Public claims and evidence (4 December 2026)

This page maps the app's public claims to the evidence behind them.

| Claim | Evidence |
|-------|----------|
| Shrinks architectural drawing-set PDFs on your PC | Automated tests, and measured test drawing sets. |
| Nothing is uploaded, and no account is required | The app has no upload or account features. The only network use is if the user opens the SpecRunner link. |
| Never overwrites the original; asks before replacing an earlier output | The original is never replaced, even if the save folder is the same folder. If the wanted name is the original itself, the desktop app uses a numbered name (`name-optimised (2).pdf`) and does not ask. If an earlier output with the same name exists, the desktop app asks (Overwrite, Keep both or Cancel). The command line never overwrites. Covered by automated tests. |
| Works on Windows | The shipped product is a Windows app, and it is built and tested on Windows. |
| Settings stay on this computer | The save folder and the total-saved figure are kept in a local settings file. A network or UNC folder is allowed; the path is still stored only in that file. Nothing is sent anywhere. Covered by automated tests. |
| Does not add new encryption by itself | Output is not encrypted unless the source was encrypted and the user chose to continue in the desktop app. The new file is then saved with AES-256 and the same permission settings. The original is not changed. Covered by automated tests. |
| PDFs that need a password to open are skipped | The app does not ask for that password and does not change the file. Covered by automated tests. |

Not claimed: printer-safe, accessibility, typical or guaranteed savings.