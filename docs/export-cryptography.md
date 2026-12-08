# Export and cryptography note

Drawing PDF Optimiser does not upload files. Output is not encrypted unless the source was encrypted and the user chose to continue in the desktop app. The new file is then saved with AES-256 and the same permission settings. The original is not changed. If a PDF needs a password to open, the app skips it and leaves the file unchanged.

The Windows build includes cryptography libraries used by third-party components:

- The Windows build may also include CPython's OpenSSL library (libcrypto) for hash algorithms.

These libraries are used for PDF password handling inside bundled third-party code. They are not used to protect files in transit. They are publicly available open-source components. See THIRD-PARTY-NOTICES.md.