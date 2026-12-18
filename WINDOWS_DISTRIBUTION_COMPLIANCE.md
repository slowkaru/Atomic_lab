# Future Windows distribution compliance checklist

This source release bundle is not a Windows binary distribution and does not
include a portable Atomic Lab application or installer. The following items
remain for any future Windows bundle. This is a checklist of open work, not a
new investigation or a compliance determination.

- Complete a version- and module-specific review of PySide6/Shiboken6, Qt,
  Qt plugins, and their third-party components; select and document the
  applicable license route and include required notices/source offers.
- Review PDFium and any other native component actually included by a future
  package, using the exact package/build contents and corresponding notices.
- Determine Microsoft Visual C++ and other Windows runtime redistribution
  requirements for the exact package output; the current evidence does not
  establish them.
- Inspect the final package file list and ensure all required notices,
  licenses, corresponding source, and redistribution permissions are present.
- Re-run this review against the exact future package and its resolved
  dependency metadata. Do not treat this source archive's package snapshot as
  a lockfile or complete SBOM.

The source archive intentionally excludes PySide6/Qt native DLLs or `.pyd`
files, Qt runtime DLLs/plugins, PDFium binaries, Microsoft runtime DLLs,
wheels, the packaged Atomic Lab application, and any installer. The package
manager installs Python dependencies separately. The available PySide6
metadata lists LGPL/GPL license choices; this candidate does not determine
which terms apply to a future Windows bundle.

**Status: future Windows binary distribution is not cleared.** No Qt,
PDFium, or Microsoft runtime investigation was performed or extended for this
checklist.
