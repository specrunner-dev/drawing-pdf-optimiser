# Dependency provenance

Developer and security record for bundled third-party binaries. This file is not shown in the app (Licences... opens only THIRD-PARTY-NOTICES.md).

## tkinterdnd2 0.7.0 and tkdnd 2.10.3

The 0.7.0 wheel used by this project is `tkinterdnd2-0.7.0-py3-none-any.whl` from PyPI:

- URL: https://files.pythonhosted.org/packages/eb/13/73054a55222b55604846d78c2e5e0c84bbe9f35bc7d6d9697a289c905b3a/tkinterdnd2-0.7.0-py3-none-any.whl
- SHA-256: `f93d4f5ad439648ba1673f15db3e271cdd08f075c87f43553ffcdde4e634a717`

Project links: https://pypi.org/project/tkinterdnd2/0.7.0/ and https://github.com/Eliav2/tkinterdnd2.

The package README attributes the compiled binaries to https://github.com/petasis/tkdnd/releases/tag/tkdnd-release-test-v2.9.5 and the Tcl 9 builds to https://github.com/Squiblydoo/tkdnd. The libraries in that wheel are named `libtkdnd2.10.3.dll`. The hashes below are of those files as shipped in the 0.7.0 wheel (computed 4 December 2026).

| File in the 0.7.0 wheel | SHA-256 |
|-------------------------|---------|
| tkinterdnd2/tkdnd/win-x64/libtkdnd2.10.3.dll | `d04d033efb45cf683b04ebe23b383bf2ea743891e2a6474a957b41da9b496f30` |
| tkinterdnd2/tkdnd/win-x64-tcl9/libtkdnd2.10.3.dll | `22dc45335018f291b98620d9d7fb2c398139306f555ce29a5032d275ca5de38a` |
| tkinterdnd2/tkdnd/win-arm64/libtkdnd2.10.3.dll | `388a3eaba0cda2fec8e2d41387d7d578cd0799bed55ebbc7191ba22346ec3caa` |
| tkinterdnd2/tkdnd/win-x86/libtkdnd2.10.3.dll | `a67d81a6072b816c97660b0b3954f9b71d2d5c902038fa1bc9f52d05447fec56` |
| tkinterdnd2/tkdnd/win-x86-tcl9/libtkdnd2.10.3.dll | `8b6092b4abbd5c6ee5cbb33fe54d26308e11b9220c7414ceaba2d79edb820eb5` |

Only the matching Windows build is shipped in the app. Licence texts and author credits are in THIRD-PARTY-NOTICES.md and `packaging/licenses-extra/tkdnd/license.terms`.
